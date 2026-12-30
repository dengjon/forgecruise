"""Unit and adapter tests for REFACTOR-003 (hosts, stdin runners, convergent review)."""

from __future__ import annotations

import errno
import http.client
import io
import json
import socket
import ssl
import subprocess
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from forgecruise.config import HostAuthConfig, ReviewPolicyConfig, load_config
from forgecruise.hosts._common import (
    GitHostError,
    HttpResponse,
    _HttpTransportError,
    _SafeRedirectHandler,
    _TrackedHTTPConnection,
    _TrackedHTTPSConnection,
    default_http_request,
    ensure_remote_branch,
    execute_http_with_retry,
    push_remote_branch,
    read_bounded_bytes,
    validate_commit_sha,
    validate_http_url,
)
from forgecruise.hosts.bitbucket import BitbucketAdapter
from forgecruise.hosts.bitbucket_cloud import BitbucketCloudAdapter
from forgecruise.hosts.bitbucket_server import BitbucketServerAdapter, parse_bitbucket_remote
from forgecruise.hosts.github import GitHubCLIAdapter, _rollup_checks
from forgecruise.hosts.gitlab import (
    GitLabAdapter,
    _is_gitlab_mr_approved,
    _parse_gitlab_remote,
    _rollup_gitlab_checks,
)
from forgecruise.hosts.local import LocalGitAdapter, LocalGitError
from forgecruise.models import (
    CheckStatus,
    CodingRequest,
    CodingResult,
    FindingDelta,
    FindingDisposition,
    FindingSeverity,
    FindingVerificationVerdict,
    Lesson,
    MergeStrategy,
    ReasoningEffort,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.review import (
    ReviewOrchestrator,
    annotate_finding_deltas,
    enforce_frozen_delta_scope,
    extract_diff_slice_for_findings,
    merge_and_dedupe_shard_findings,
    split_unified_diff_by_file,
)
from forgecruise.store import RuntimeStore
from forgecruise.workspace import (
    GitRepoLocks,
    GitWorktreeSandbox,
    classify_merge_tree_write_result,
)


def _sample_spec(
    *,
    review_model: str | None = None,
    review_effort: ReasoningEffort | None = None,
) -> SpecContract:
    return SpecContract(
        id="REFACTOR-003",
        slug="hosts-runners-review",
        title="Harden hosts, runners, and convergent review",
        kind=SpecKind.REFACTOR,
        status=SpecStatus.ACTIVE,
        target_branch="main",
        allowed_paths=["app/"],
        body_markdown="## Goal\nHarden adapters and review.\n",
        review_model=review_model,
        review_effort=review_effort,
    )


def _make_finding(
    *,
    fid: str = "run-1-r0-f1",
    round_num: int = 0,
    severity: FindingSeverity = FindingSeverity.MAJOR,
    category: str = "correctness",
    file_path: str | None = "app/service.py",
    line: int | None = 10,
    title: str = "Unhandled division by zero",
    detail: str = "Crashes when divisor is zero.",
    evidence_trace: str = "app/service.py:10 -> div(1, 0) -> ZeroDivisionError",
    origin_finding_id: str | None = None,
    disposition: FindingDisposition = FindingDisposition.ACTIVE,
) -> ReviewFinding:
    return ReviewFinding(
        id=fid,
        run_id="run-1",
        round_num=round_num,
        severity=severity,
        category=category,
        file_path=file_path,
        line=line,
        title=title,
        detail=detail,
        evidence_trace=evidence_trace,
        origin_finding_id=origin_finding_id,
        disposition=disposition,
    )


def _json_resp(
    data: Any,
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> HttpResponse:
    return HttpResponse(
        status=status,
        body=json.dumps(data).encode("utf-8"),
        headers=headers or {},
    )


# ---------------------------------------------------------------------------
# 1. Shared hosts/_common.py security & resilience
# ---------------------------------------------------------------------------


def test_common_http_ssrf_blocking_byte_cap_redirect_stripping_and_retries() -> None:
    # (a) Block file:// and non-http(s) SSRF URLs
    with pytest.raises(GitHostError, match="Blocked unsafe URL"):
        validate_http_url("file:///etc/passwd")
    with pytest.raises(GitHostError, match="Blocked unsafe URL"):
        default_http_request("GET", "file:///etc/passwd", {}, None, 5)
    with pytest.raises(GitHostError, match="Blocked unsafe URL"):
        validate_http_url("ftp://example.com/resource")

    # (b) Hard response byte cap prevents OOM
    huge_stream = io.BytesIO(b"A" * (200 * 1024))
    capped = read_bounded_bytes(huge_stream, 1024)
    assert len(capped) == 1024

    # (c) Cross-host and scheme-downgrade redirects strip auth headers
    handler = _SafeRedirectHandler()
    orig_req = urllib.request.Request(
        "https://gitlab.corp.internal/api/v4/projects/1",
        headers={
            "PRIVATE-TOKEN": "glpat-secret-123",
            "Authorization": "Bearer secret-456",
            "Accept": "application/json",
        },
        method="GET",
    )
    cross_host = handler.redirect_request(
        orig_req, None, 302, "Found", {}, "https://evil.example.net/steal"
    )
    assert cross_host is not None
    cross_headers = {k.lower(): v for k, v in cross_host.header_items()}
    assert "private-token" not in cross_headers
    assert "authorization" not in cross_headers
    assert cross_headers.get("accept") == "application/json"

    downgrade = handler.redirect_request(
        orig_req, None, 302, "Found", {}, "http://gitlab.corp.internal/downgraded"
    )
    assert downgrade is not None
    down_headers = {k.lower(): v for k, v in downgrade.header_items()}
    assert "private-token" not in down_headers
    assert "authorization" not in down_headers

    # Redirect to file:// is blocked
    with pytest.raises(GitHostError, match="Blocked unsafe URL"):
        handler.redirect_request(orig_req, None, 302, "Found", {}, "file:///etc/shadow")

    # (d) Retry with backoff on 429 (Retry-After) and 502/503/504
    sleeps: list[float] = []
    responses = [
        HttpResponse(status=429, body=b"rate limited", headers={"Retry-After": "1.5"}),
        HttpResponse(status=503, body=b"unavailable", headers={}),
        HttpResponse(status=200, body=b'{"ok": true}', headers={}),
    ]

    def flaky_http(_m: str, _u: str, _h: dict[str, str], _b: bytes | None, _t: int) -> HttpResponse:
        return responses.pop(0)

    final_resp = execute_http_with_retry(
        flaky_http,
        "GET",
        "https://gitlab.corp.internal/api/v4/projects/1",
        {},
        None,
        10,
        max_attempts=3,
        base_delay_sec=0.25,
        sleep_fn=sleeps.append,
    )
    assert final_resp.status == 200
    assert sleeps == [1.5, 0.5]

    # Strict commit SHA validation
    assert validate_commit_sha("deadbeef1234") == "deadbeef1234"
    with pytest.raises(GitHostError, match="Invalid commit SHA"):
        validate_commit_sha("../statuses/hack")
    with pytest.raises(GitHostError, match="Invalid commit SHA"):
        validate_commit_sha("xyz123456")


def test_common_remote_branch_helpers_ignore_stale_tracking_ref_when_fetch_fails(
    tmp_path: Path,
) -> None:
    """When `git fetch origin <branch>` fails (e.g. deleted remotely), never trust stale ref."""
    locks = GitRepoLocks()
    stale_sha = "1" * 40
    base_sha = "2" * 40
    recorded: list[list[str]] = []
    remote_exists = False

    def fake_run_git(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
        nonlocal remote_exists
        recorded.append(list(args))
        if args == ["fetch", "origin", "fc/deleted-branch"]:
            if remote_exists:
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(
                args, 128, stdout="", stderr="fatal: couldn't find remote ref fc/deleted-branch"
            )
        if args == ["fetch", "origin", "main"]:
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if args == ["rev-parse", "--verify", "refs/remotes/origin/fc/deleted-branch"]:
            # Stale local tracking ref still exists even though remote branch was deleted!
            sha = base_sha if remote_exists else stale_sha
            return subprocess.CompletedProcess(args, 0, stdout=f"{sha}\n", stderr="")
        if args == ["rev-parse", "--verify", "refs/remotes/origin/main"]:
            return subprocess.CompletedProcess(args, 0, stdout=f"{base_sha}\n", stderr="")
        if args == ["push", "origin", f"{base_sha}:refs/heads/fc/deleted-branch"]:
            remote_exists = True
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if args == ["push", "origin", "refs/heads/fc/deleted-branch:refs/heads/fc/deleted-branch"]:
            remote_exists = True
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if check:
            raise AssertionError(f"Unexpected git args: {args}")
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="unexpected")

    # 1. ensure_remote_branch must push/recreate the branch rather than returning stale_sha
    ensured_sha = ensure_remote_branch(
        repo_root=tmp_path,
        branch_name="fc/deleted-branch",
        base_branch="main",
        push_branch=True,
        repo_locks=locks,
        run_git=fake_run_git,
    )
    assert ensured_sha == base_sha
    assert ["push", "origin", f"{base_sha}:refs/heads/fc/deleted-branch"] in recorded

    # 2. push_remote_branch(force_push=False) must still push when fetch fails even if
    # stale local tracking ref equals head_sha!
    recorded.clear()
    remote_exists = False
    push_remote_branch(
        branch_name="fc/deleted-branch",
        head_sha=stale_sha,
        force_push=False,
        push_branch=True,
        repo_locks=locks,
        run_git=fake_run_git,
    )
    assert [
        "push",
        "origin",
        "refs/heads/fc/deleted-branch:refs/heads/fc/deleted-branch",
    ] in recorded


# ---------------------------------------------------------------------------
# 2. GitHubCLIAdapter hardening
# ---------------------------------------------------------------------------


def test_github_expected_status_pagination_base_edit_409_and_read_retries(tmp_path: Path) -> None:
    # StatusContext state="EXPECTED" must be PENDING (never fail-open PASSED)
    st_expected, summary_expected = _rollup_checks(
        [{"context": "ci/required", "state": "EXPECTED"}]
    )
    assert st_expected == CheckStatus.PENDING
    assert "ci/required" in summary_expected

    # Unknown check conclusion / status also fails closed to PENDING
    st_unknown, _ = _rollup_checks([{"name": "ci/weird", "status": "COMPLETED", "conclusion": "X"}])
    assert st_unknown == CheckStatus.PENDING

    # Test read-only gh retries, --base on edit, 409 create recovery, and GraphQL pagination
    sleeps: list[float] = []
    calls: list[list[str]] = []
    view_failures_remaining = 2
    create_attempted = False

    def fake_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal view_failures_remaining, create_attempted
        calls.append(list(argv))
        assert kwargs.get("timeout") is not None

        if argv[1:3] == ["pr", "view"]:
            if view_failures_remaining > 0:
                view_failures_remaining -= 1
                return subprocess.CompletedProcess(
                    argv, 1, stdout="", stderr="Something went wrong while executing your query"
                )
            if not create_attempted:
                return subprocess.CompletedProcess(
                    argv, 1, stdout="", stderr="no pull requests found"
                )
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "number": 55,
                        "url": "https://github.com/org/repo/pull/55",
                        "headRefName": "fc/REFACTOR-003",
                        "baseRefName": "release/v2",
                        "headRefOid": "abcdef123456",
                        "state": "OPEN",
                        "reviewDecision": "REVIEW_REQUIRED",
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [{"context": "ci/req", "state": "EXPECTED"}],
                    }
                ),
                stderr="",
            )

        if argv[1:3] == ["pr", "create"]:
            create_attempted = True
            # Simulate race where PR already exists (HTTP 409 / already exists)
            return subprocess.CompletedProcess(
                argv,
                1,
                stdout="",
                stderr="a pull request for branch 'fc/REFACTOR-003' already exists",
            )

        if argv[1:3] == ["pr", "edit"]:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        if argv[1:3] == ["pr", "list"]:
            # Return 100 items to trigger full GraphQL cursor pagination beyond 100
            items = [
                {
                    "number": idx,
                    "url": f"https://github.com/org/repo/pull/{idx}",
                    "headRefName": f"fc/SPEC-{idx:03d}",
                    "baseRefName": "main",
                    "headRefOid": f"{idx:040x}",
                    "state": "OPEN",
                    "reviewDecision": "",
                    "latestReviews": [],
                    "mergeStateStatus": "CLEAN",
                    "statusCheckRollup": [],
                }
                for idx in range(1, 101)
            ]
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(items), stderr="")

        if argv[1:3] == ["api", "graphql"]:
            if "endCursor=cursor-page-2" in argv:
                page2 = {
                    "data": {
                        "repository": {
                            "pullRequests": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [
                                    {
                                        "number": 101,
                                        "url": "https://github.com/org/repo/pull/101",
                                        "headRefName": "fc/SPEC-101",
                                        "baseRefName": "main",
                                        "headRefOid": "1" * 40,
                                        "state": "OPEN",
                                        "reviewDecision": "APPROVED",
                                        "mergeStateStatus": "CLEAN",
                                        "latestReviews": {
                                            "pageInfo": {"hasNextPage": False},
                                            "nodes": [
                                                {
                                                    "state": "APPROVED",
                                                    "author": {
                                                        "__typename": "User",
                                                        "login": "alice",
                                                    },
                                                }
                                            ],
                                        },
                                        "commits": {"nodes": []},
                                    }
                                ],
                            }
                        }
                    }
                }
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(page2), stderr="")
            page1 = {
                "data": {
                    "repository": {
                        "pullRequests": {
                            "pageInfo": {"hasNextPage": True, "endCursor": "cursor-page-2"},
                            "nodes": [
                                {
                                    "number": 1,
                                    "url": "https://github.com/org/repo/pull/1",
                                    "headRefName": "fc/SPEC-001",
                                    "baseRefName": "main",
                                    "headRefOid": "a" * 40,
                                    "state": "OPEN",
                                    "reviewDecision": "",
                                    "mergeStateStatus": "CLEAN",
                                    "latestReviews": {"nodes": []},
                                    "commits": {"nodes": []},
                                }
                            ],
                        }
                    }
                }
            }
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(page1), stderr="")

        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    adapter = GitHubCLIAdapter(
        tmp_path,
        gh_bin="gh",
        push_branch=False,
        runner_fn=fake_runner,
        read_retry_attempts=3,
        read_retry_base_delay_sec=0.1,
        sleep_fn=sleeps.append,
    )
    pr = adapter.ensure_pull_request(
        spec=_sample_spec(),
        branch_name="fc/REFACTOR-003",
        target_branch="release/v2",
        head_sha="abcdef123456",
        body="Body",
    )
    assert pr.number == 55
    assert pr.checks_status == CheckStatus.PENDING
    assert sleeps == [0.1, 0.2]

    # Verify 409/already-exists recovery invoked `gh pr edit` WITH `--base release/v2`
    edit_cmds = [c for c in calls if c[1:3] == ["pr", "edit"]]
    assert len(edit_cmds) == 1
    assert "--base" in edit_cmds[0]
    assert edit_cmds[0][edit_cmds[0].index("--base") + 1] == "release/v2"

    # Paginates beyond 100 open PRs via GraphQL cursor
    open_prs = adapter.list_open_pull_requests("fc/")
    assert [item.number for item in open_prs] == [1, 101]


# ---------------------------------------------------------------------------
# 3. GitLabAdapter hardening
# ---------------------------------------------------------------------------


def test_gitlab_fail_closed_statuses_pagination_changes_requested_sha_filter_and_subpath(
    tmp_path: Path,
) -> None:
    # Reverse-proxy subpath parsing
    web_base, proj_path = _parse_gitlab_remote(
        "https://git.corp.internal/gitlab/platform/engine.git",
        base_subpath="gitlab",
    )
    assert web_base == "https://git.corp.internal/gitlab"
    assert proj_path == "platform/engine"

    # Approval rejects requested_changes / changes_requested
    assert (
        _is_gitlab_mr_approved(
            {"approved": True, "approved_by": [{"user": {"username": "bob"}}], "approvals_left": 0},
            {"detailed_merge_status": "requested_changes"},
        )
        is False
    )
    assert (
        _is_gitlab_mr_approved(
            {
                "approved": True,
                "changes_requested": True,
                "approved_by": [{"user": {"username": "bob"}}],
            }
        )
        is False
    )

    # Unknown status maps fail-closed to PENDING
    st, _ = _rollup_gitlab_checks({"id": 1, "status": "manual_review_unknown"}, [])
    assert st == CheckStatus.PENDING

    host_auth = HostAuthConfig(
        provider="gitlab",
        api_base_url="https://git.corp.internal/gitlab",
        token_env="GL_BOT",
    )
    locks = GitRepoLocks()
    seen_urls: list[str] = []

    def fake_http(
        method: str, url: str, _headers: dict[str, str], _body: bytes | None, _timeout: int
    ) -> HttpResponse:
        seen_urls.append(url)
        assert "/gitlab/api/v4/projects/platform%2Fengine/" in url

        # Paginated open MRs (2 pages)
        if url.endswith("/merge_requests?state=opened&per_page=100"):
            return _json_resp(
                [
                    {
                        "iid": 1,
                        "state": "opened",
                        "source_branch": "fc/FEAT-001",
                        "target_branch": "main",
                        "sha": "aaaa1111",
                        "has_conflicts": False,
                        "head_pipeline": {"id": 10, "status": "success", "sha": "aaaa1111"},
                    }
                ],
                headers={"X-Next-Page": "2"},
            )
        if url.endswith("/merge_requests?state=opened&per_page=100&page=2"):
            return _json_resp(
                [
                    {
                        "iid": 2,
                        "state": "opened",
                        "source_branch": "fc/FEAT-002",
                        "target_branch": "main",
                        "sha": "bbbb2222",
                        "has_conflicts": False,
                        "head_pipeline": {"id": 20, "status": "success", "sha": "bbbb2222"},
                    }
                ],
                headers={"X-Next-Page": ""},
            )
        if url.endswith("/approvals"):
            return _json_resp({"approved": False, "approved_by": []})
        # Fail-closed HTTP 500 on /statuses for aaaa1111 -> PENDING!
        if "/repository/commits/aaaa1111/statuses" in url:
            return HttpResponse(status=500, body=b"internal error")
        if "/repository/commits/bbbb2222/statuses" in url:
            return _json_resp([{"id": 1, "name": "ci", "status": "success"}])

        # get_failed_checks_log ignores stale pipeline with mismatched SHA
        if url.endswith("/merge_requests/9"):
            return _json_resp(
                {
                    "iid": 9,
                    "state": "opened",
                    "sha": "cccc3333",
                    "head_pipeline": {"id": 90, "status": "failed", "sha": "old00000"},
                }
            )
        if "/merge_requests/9/pipelines" in url:
            return _json_resp(
                [
                    {"id": 90, "status": "failed", "sha": "old00000"},
                    {"id": 91, "status": "failed", "sha": "cccc3333"},
                ]
            )
        if "/pipelines/91/jobs" in url:
            return _json_resp([{"id": 500, "name": "pytest", "stage": "test"}])
        if "/jobs/500/trace" in url:
            return HttpResponse(status=200, body=(b"FAILED tests/test_x.py::test_a\n" * 5000))
        raise AssertionError(f"Unexpected GitLab call: {method} {url}")

    adapter = GitLabAdapter(
        tmp_path,
        host_auth=host_auth,
        repo_url="https://git.corp.internal/gitlab/platform/engine.git",
        http_fn=fake_http,
        env={"GL_BOT": "glpat-bot-token"},
        repo_locks=locks,
        sleep_fn=lambda _s: None,
    )
    assert adapter.repo_locks is locks

    prs = adapter.list_open_pull_requests("fc/")
    assert [p.number for p in prs] == [1, 2]
    assert prs[0].checks_status == CheckStatus.PENDING  # HTTP 500 failed closed!
    assert prs[1].checks_status == CheckStatus.PASSED

    # Stale pipeline #90 skipped; matching SHA pipeline #91 job trace fetched & bounded
    log = adapter.get_failed_checks_log(pr_number=9, head_sha="cccc3333", max_bytes=512)
    assert len(log.encode("utf-8")) <= 512
    assert "pytest (#500)" in log
    assert not any("/pipelines/90/jobs" in u for u in seen_urls)


# ---------------------------------------------------------------------------
# 4. Bitbucket Server & Cloud split, diffstat conflicts, pagination, subpath
# ---------------------------------------------------------------------------


def test_bitbucket_split_cloud_diffstat_conflicts_pagination_and_subpath(tmp_path: Path) -> None:
    # Reverse-proxy subpath parsing
    base_scm, proj, slug = parse_bitbucket_remote(
        "https://corp.example.com/bitbucket/scm/ENG/payments.git"
    )
    assert (base_scm, proj, slug) == ("https://corp.example.com/bitbucket", "ENG", "payments")
    base_web, proj2, slug2 = parse_bitbucket_remote(
        "https://corp.example.com/bitbucket/projects/ENG/repos/payments"
    )
    assert (base_web, proj2, slug2) == ("https://corp.example.com/bitbucket", "ENG", "payments")

    locks = GitRepoLocks()
    server_adapter = BitbucketAdapter(
        tmp_path,
        host_auth=HostAuthConfig(
            provider="bitbucket",
            flavor="server",
            api_base_url="https://corp.example.com/bitbucket",
            project_key="ENG",
            repo_slug="payments",
            token_env="BB_BOT",
        ),
        repo_locks=locks,
        env={"BB_BOT": "BBDC-token-123"},
    )
    assert isinstance(server_adapter.delegate, BitbucketServerAdapter)
    assert server_adapter.delegate.repo_locks is locks

    # Cloud adapter: diffstat conflict detection + pagination + fail-closed statuses
    cloud_auth = HostAuthConfig(
        provider="bitbucket",
        flavor="cloud",
        namespace="acme",
        repo_slug="api",
        token_env="BB_CLOUD",
    )

    def fake_cloud_http(
        method: str, url: str, _headers: dict[str, str], _body: bytes | None, _timeout: int
    ) -> HttpResponse:
        if url.endswith("/pullrequests?state=OPEN&pagelen=50"):
            return _json_resp(
                {
                    "values": [
                        {
                            "id": 10,
                            "state": "OPEN",
                            "source": {
                                "branch": {"name": "fc/FEAT-001"},
                                "commit": {"hash": "1111aaaa"},
                            },
                            "destination": {"branch": {"name": "main"}},
                            "participants": [],
                        }
                    ],
                    "next": "https://api.bitbucket.org/2.0/repositories/acme/api/pullrequests?state=OPEN&pagelen=50&page=2",
                }
            )
        if url.endswith("/pullrequests?state=OPEN&pagelen=50&page=2"):
            return _json_resp(
                {
                    "values": [
                        {
                            "id": 20,
                            "state": "OPEN",
                            "source": {
                                "branch": {"name": "fc/FEAT-002"},
                                "commit": {"hash": "2222bbbb"},
                            },
                            "destination": {"branch": {"name": "main"}},
                            "participants": [],
                        }
                    ]
                }
            )
        if url.endswith("/pullrequests/10/diffstat"):
            return _json_resp(
                {
                    "values": [{"status": "modified"}],
                    "next": "https://api.bitbucket.org/2.0/repositories/acme/api/pullrequests/10/diffstat?page=2",
                }
            )
        if url.endswith("/pullrequests/10/diffstat?page=2"):
            return _json_resp({"values": [{"status": "merge conflict"}]})
        if url.endswith("/pullrequests/20/diffstat"):
            return _json_resp({"values": [{"status": "modified"}]})
        if url.endswith("/commit/1111aaaa/statuses"):
            return HttpResponse(status=403, body=b"forbidden")
        if url.endswith("/commit/2222bbbb/statuses"):
            return _json_resp({"values": [{"state": "SUCCESSFUL", "key": "ci"}]})
        raise AssertionError(f"Unexpected Cloud call: {method} {url}")

    cloud_adapter = BitbucketAdapter(
        tmp_path,
        host_auth=cloud_auth,
        http_fn=fake_cloud_http,
        repo_locks=locks,
        env={"BB_CLOUD": "ATBBcloud123"},
        sleep_fn=lambda _s: None,
    )
    assert isinstance(cloud_adapter.delegate, BitbucketCloudAdapter)
    open_prs = cloud_adapter.list_open_pull_requests("fc/")
    assert [p.number for p in open_prs] == [10, 20]
    # PR #10 has paginated diffstat conflict AND HTTP 403 build status -> fail-closed!
    assert open_prs[0].mergeable is False
    assert open_prs[0].checks_status == CheckStatus.PENDING
    # PR #20 is clean and green
    assert open_prs[1].mergeable is True
    assert open_prs[1].checks_status == CheckStatus.PASSED


# ---------------------------------------------------------------------------
# 5. LocalGitAdapter atomic CAS order & REBASE root-commit + author date
# ---------------------------------------------------------------------------


def test_local_git_adapter_rebase_preserves_author_date_and_handles_root_commit(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    adapter = LocalGitAdapter(temp_repo, runtime_store)
    original_date = "2024-05-06T07:08:09+00:00"

    # Create an orphan branch with a root commit (0 parents) and a distinct author date
    def _git(args: list[str], extra_env: dict[str, str] | None = None) -> str:
        proc = adapter._run_git(args, extra_env=extra_env)
        return proc.stdout.strip()

    _git(["checkout", "--orphan", "fc/root-rebase"])
    _git(["rm", "-rf", "."], extra_env=None)
    (temp_repo / "orphan_file.txt").write_text("hello from root\n", encoding="utf-8")
    _git(["add", "orphan_file.txt"])
    _git(
        [
            "-c",
            "user.name=Author One",
            "-c",
            "user.email=author1@example.com",
            "commit",
            "-m",
            "feat: orphan root commit",
        ],
        extra_env={
            "GIT_AUTHOR_NAME": "Author One",
            "GIT_AUTHOR_EMAIL": "author1@example.com",
            "GIT_AUTHOR_DATE": original_date,
        },
    )
    root_sha = _git(["rev-parse", "HEAD"])
    # Switch working tree back to main
    _git(["checkout", "main"])

    spec = _sample_spec()
    pr = adapter.ensure_pull_request(
        spec=spec,
        branch_name="fc/root-rebase",
        target_branch="main",
        head_sha=root_sha,
        body="Orphan root rebase PR",
    )
    merge_sha = adapter.merge_pull_request(
        pr_number=pr.number,
        target_branch="main",
        commit_title="feat: rebase orphan",
        merge_strategy=MergeStrategy.REBASE,
    )
    assert merge_sha
    assert (temp_repo / "orphan_file.txt").read_text(encoding="utf-8") == "hello from root\n"
    rebased_date = _git(["show", "-s", "--format=%aI", merge_sha])
    assert datetime.fromisoformat(rebased_date) == datetime.fromisoformat(original_date)
    assert _git(["show", "-s", "--date=raw", "--format=%ad", merge_sha]) == _git(
        ["show", "-s", "--date=raw", "--format=%ad", root_sha]
    )

    # Verify CAS update-ref runs BEFORE read-tree so CAS failure never mutates working tree
    call_order: list[str] = []
    real_run = adapter._run_git

    def spying_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args and args[0] in {"update-ref", "read-tree"}:
            call_order.append(args[0])
            if args[0] == "update-ref":
                raise LocalGitError("CAS mismatch simulated")
        return real_run(args, **kwargs)

    adapter._run_git = spying_run  # type: ignore[method-assign]
    adapter.ensure_branch(branch_name="fc/cas-test", base_branch="main")
    pr2 = adapter.ensure_pull_request(
        spec=spec,
        branch_name="fc/cas-test",
        target_branch="main",
        head_sha=merge_sha,
        body="CAS test",
    )
    with pytest.raises(LocalGitError, match="CAS mismatch simulated"):
        adapter.merge_pull_request(
            pr_number=pr2.number,
            target_branch="main",
            commit_title="cas",
            merge_strategy=MergeStrategy.SQUASH,
        )
    assert call_order == ["update-ref"]


# ---------------------------------------------------------------------------
# 6. Convergent Review: fuzzy frozen-delta, diff unquoting, skeptic slices,
#    cross-category shard dedup, and annotate_finding_deltas()
# ---------------------------------------------------------------------------


def test_diff_unquoting_octal_utf8_single_side_quoted_and_space_b_slash() -> None:
    diff_text = (
        'diff --git "a/docs/\\344\\270\\255\\346\\226\\207.md" '
        '"b/docs/\\344\\270\\255\\346\\226\\207.md"\n'
        "index 111..222 100644\n"
        '--- "a/docs/\\344\\270\\255\\346\\226\\207.md"\n'
        '+++ "b/docs/\\344\\270\\255\\346\\226\\207.md"\n'
        "@@ -1 +1 @@\n-old\n+new\n"
        'diff --git a/plain.txt "b/docs/\\344\\270\\255\\346\\226\\207_renamed.txt"\n'
        "similarity index 100%\n"
        "rename from plain.txt\n"
        'rename to "docs/\\344\\270\\255\\346\\226\\207_renamed.txt"\n'
        "diff --git a/dir b/file.py b/dir b/file.py\n"
        "index 333..444 100644\n"
        "--- a/dir b/file.py\n"
        "+++ b/dir b/file.py\n"
        "@@ -1 +1 @@\n-a = 1\n+a = 2\n"
    )
    parts = split_unified_diff_by_file(diff_text)
    assert [path for path, _ in parts] == [
        "docs/中文.md",
        "docs/中文_renamed.txt",
        "dir b/file.py",
    ]


def test_enforce_frozen_delta_scope_retains_reworded_blocker_and_blocks_spoofed_origin() -> None:
    ledger = [
        _make_finding(
            fid="run-1-r0-f1",
            round_num=0,
            severity=FindingSeverity.BLOCKER,
            file_path="app/calc.py",
            line=12,
            title="Unhandled division by zero in rate calculator",
        )
    ]
    round1 = [
        # Explicit origin_finding_id referencing app/calc.py stays blocking even with reworded title
        _make_finding(
            fid="run-1-r1-f1",
            round_num=1,
            severity=FindingSeverity.BLOCKER,
            category="reliability",
            file_path="app/calc.py",
            line=14,
            title="Division by zero crash remains unhandled in calculator",
            origin_finding_id="run-1-r0-f1",
        ),
        # Spoofed origin_finding_id referencing app/calc.py but placed on untouched app/other.py
        _make_finding(
            fid="run-1-r1-f2",
            round_num=1,
            severity=FindingSeverity.MAJOR,
            file_path="app/other.py",
            line=50,
            title="Unrelated nit on untouched file",
            origin_finding_id="run-1-r0-f1",
        ),
    ]
    filtered = enforce_frozen_delta_scope(round1, ledger=ledger, delta_changed_files=[])
    by_id = {f.id: f for f in filtered}
    assert by_id["run-1-r1-f1"].severity == FindingSeverity.BLOCKER
    assert by_id["run-1-r1-f1"].disposition == FindingDisposition.ACTIVE
    assert by_id["run-1-r1-f1"].origin_finding_id == "run-1-r0-f1"

    assert by_id["run-1-r1-f2"].severity == FindingSeverity.MINOR
    assert by_id["run-1-r1-f2"].disposition == FindingDisposition.DOWNGRADED_OUT_OF_SCOPE


def test_cross_category_shard_dedup_coherent_pairing_and_skeptic_slice(temp_repo: Path) -> None:
    # 1. Cross-category shard dedup keeps coherent (detail, evidence_trace, line) from winner
    shard_a = ReviewResult(
        summary="Shard A",
        findings=[
            _make_finding(
                fid="s1-f1",
                severity=FindingSeverity.MAJOR,
                category="correctness",
                file_path="app/auth.py",
                line=40,
                title="Missing signature verification on webhook token",
                detail="Short detail A.",
                evidence_trace="app/auth.py:40 -> short",
            )
        ],
    )
    shard_b = ReviewResult(
        summary="Shard B",
        findings=[
            _make_finding(
                fid="s2-f1",
                severity=FindingSeverity.BLOCKER,
                category="security",
                file_path="app/auth.py",
                line=42,
                title="Webhook token signature verification missing",
                detail="Detailed security trace B.",
                evidence_trace="app/auth.py:42 -> verify() skipped -> forged webhook accepted",
            )
        ],
    )
    merged = merge_and_dedupe_shard_findings([shard_a, shard_b], run_id="run-x", round_num=0)
    assert len(merged.findings) == 1
    winner = merged.findings[0]
    assert winner.severity == FindingSeverity.BLOCKER
    assert winner.line == 42
    assert winner.detail == "Detailed security trace B."
    assert "app/auth.py:42" in winner.evidence_trace

    # 2. Orchestrator reconciles policy=None with skeptic_verifier_mode="auto" (skips same-model
    # self-audits), propagates (model, effort), supplies exact per-finding full-PR diff slice,
    # and rewrites stale summary on downgrade!
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    spec = _sample_spec(review_model="review-pro", review_effort=ReasoningEffort.HIGH)
    wt_path, base_sha = sandbox.prepare_worktree(spec.id, "fc/REFACTOR-003-rev", "main")
    try:
        (wt_path / "app" / "target.py").write_text("TARGET_BUG = 1\n", encoding="utf-8")
        (wt_path / "app" / "noise.py").write_text(
            "NOISE = " + ("1" * 2000) + "\n", encoding="utf-8"
        )
        head_sha = sandbox.commit_all(wt_path, "feat: target + noise")
        full_diff = sandbox.get_diff(wt_path, base_sha)

        sliced_diff, sliced_files = extract_diff_slice_for_findings(
            full_diff,
            [_make_finding(file_path="app/target.py")],
        )
        assert sliced_files == ["app/target.py"]
        assert "TARGET_BUG = 1" in sliced_diff
        assert "NOISE =" not in sliced_diff

        class RecordingLLMRunner:
            def __init__(self) -> None:
                self.calls: list[ReviewRequest] = []

            def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
                return CodingResult(summary="noop")

            def run_review(self, request: ReviewRequest) -> ReviewResult:
                self.calls.append(request)
                if request.review_mode == ReviewMode.SKEPTIC_VERIFY:
                    return ReviewResult(
                        summary="Downgraded to minor",
                        verdicts=[
                            FindingVerificationVerdict(
                                finding_id=request.prior_findings[0].id,
                                confirmed=True,
                                adjusted_severity=FindingSeverity.MINOR,
                                rationale="Non-blocking logging nit.",
                            )
                        ],
                    )
                return ReviewResult(
                    summary="Found 1 blocking issue",
                    findings=[
                        _make_finding(
                            fid=f"{request.run_id}-r{request.round_num}-f1",
                            severity=FindingSeverity.MAJOR,
                            file_path="app/target.py",
                            line=1,
                            title="Target issue",
                        )
                    ],
                )

        # Default policy=None -> skeptic_verifier_mode is "auto" and skips same-model self-audit!
        rec_default = RecordingLLMRunner()
        orch_default = ReviewOrchestrator(sandbox=sandbox, runner=rec_default)
        assert orch_default.policy.skeptic_verifier_mode == "auto"
        res_default = orch_default.execute_review(
            run_id="run-def",
            spec=spec,
            worktree_path=wt_path,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=full_diff,
            changed_files=["app/target.py", "app/noise.py"],
        )
        assert res_default.passed is False
        assert [c.review_mode for c in rec_default.calls] == [ReviewMode.DISCOVERY]
        assert rec_default.calls[0].model == "review-pro"
        assert rec_default.calls[0].effort == ReasoningEffort.HIGH

        # Opt-in skeptic_verifier_mode="blocking_only": file slice, model/effort, updated summary
        rec_optin = RecordingLLMRunner()
        orch_optin = ReviewOrchestrator(
            sandbox=sandbox,
            runner=rec_optin,
            policy=ReviewPolicyConfig(
                skeptic_verifier_mode="blocking_only",
                skeptic_verifier_model="skeptic-fast",
                skeptic_verifier_effort=ReasoningEffort.LOW,
            ),
        )
        res_optin = orch_optin.execute_review(
            run_id="run-opt",
            spec=spec,
            worktree_path=wt_path,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=full_diff,
            changed_files=["app/target.py", "app/noise.py"],
        )
        assert res_optin.passed is True
        assert "passed" in res_optin.summary.lower()
        assert "downgraded by Skeptic Verifier" in res_optin.summary
        skeptic_req = rec_optin.calls[1]
        assert skeptic_req.review_mode == ReviewMode.SKEPTIC_VERIFY
        assert skeptic_req.model == "skeptic-fast"
        assert skeptic_req.effort == ReasoningEffort.LOW
        assert skeptic_req.changed_files == ["app/target.py"]
        assert "TARGET_BUG = 1" in skeptic_req.diff_text
        assert "NOISE =" not in skeptic_req.diff_text
        assert skeptic_req.delta_diff_text == ""
    finally:
        sandbox.cleanup_worktree(wt_path)


def test_annotate_finding_deltas_unicode_monotonic_pass1_and_3round_severity() -> None:
    # 1. 3-round downgrade-then-escalate: R0 BLOCKER -> R1 MINOR -> R2 MAJOR
    r0 = [
        _make_finding(
            fid="r0-f1",
            round_num=0,
            severity=FindingSeverity.BLOCKER,
            file_path="app/parser.py",
            title="处理空指针异常失败",
        ),
        _make_finding(
            fid="r0-f2",
            round_num=0,
            severity=FindingSeverity.MAJOR,
            file_path="app/clean.py",
            title="Fixed in round 1",
        ),
    ]
    r1 = [
        # Unicode CJK reworded match -> downgraded to MINOR
        _make_finding(
            fid="r1-f1",
            round_num=1,
            severity=FindingSeverity.MINOR,
            file_path="app/parser.py",
            title="空指针异常未处理",
        ),
        # Filtered finding excluded from matching
        _make_finding(
            fid="r1-filtered",
            round_num=1,
            severity=FindingSeverity.MINOR,
            file_path="app/other.py",
            title="Refuted item",
            disposition=FindingDisposition.REFUTED_BY_VERIFIER,
        ),
    ]
    r2 = [
        # Re-escalated from R1 MINOR -> R2 MAJOR
        _make_finding(
            fid="r2-f1",
            round_num=2,
            severity=FindingSeverity.MAJOR,
            file_path="app/parser.py",
            title="空指针异常未处理",
            origin_finding_id="r1-f1",
        ),
        # Brand new finding in R2
        _make_finding(
            fid="r2-new",
            round_num=2,
            severity=FindingSeverity.MAJOR,
            file_path="app/brand_new.py",
            title="Brand new regression",
        ),
    ]

    annotated = annotate_finding_deltas({0: r0, 1: r1, 2: r2})
    by_id = {f.id: f for items in annotated.values() for f in items}

    assert by_id["r0-f1"].delta == FindingDelta.OPEN
    assert by_id["r0-f1"].previous_severity is None
    assert by_id["r0-f2"].delta == FindingDelta.FIXED

    # R1 was downgraded (BLOCKER -> MINOR): RECURRED with previous_severity=BLOCKER (NOT ESCALATED!)
    assert by_id["r1-f1"].delta == FindingDelta.RECURRED
    assert by_id["r1-f1"].previous_severity == FindingSeverity.BLOCKER
    assert by_id["r1-filtered"].delta is None
    assert by_id["r1-filtered"].previous_severity is None

    # R2 escalated relative to R1 (MINOR -> MAJOR): ESCALATED with previous_severity=MINOR!
    assert by_id["r2-f1"].delta == FindingDelta.ESCALATED
    assert by_id["r2-f1"].previous_severity == FindingSeverity.MINOR
    assert by_id["r2-new"].delta == FindingDelta.NEW
    assert by_id["r2-new"].previous_severity is None

    # 2. Monotonic Pass-1 deduplication: two R1 findings citing same origin_finding_id
    dup_annotated = annotate_finding_deltas(
        {
            0: [_make_finding(fid="a0", round_num=0, severity=FindingSeverity.MAJOR)],
            1: [
                _make_finding(
                    fid="a1",
                    round_num=1,
                    severity=FindingSeverity.MAJOR,
                    origin_finding_id="a0",
                ),
                _make_finding(
                    fid="a2",
                    round_num=1,
                    severity=FindingSeverity.MAJOR,
                    file_path="app/service.py",
                    title="Completely separate issue",
                    origin_finding_id="a0",
                ),
            ],
        }
    )
    dup_by_id = {f.id: f for items in dup_annotated.values() for f in items}
    assert dup_by_id["a1"].delta == FindingDelta.RECURRED
    assert dup_by_id["a1"].previous_severity == FindingSeverity.MAJOR
    # Second finding cannot double-claim a0 -> marked NEW
    assert dup_by_id["a2"].delta == FindingDelta.NEW
    assert dup_by_id["a2"].previous_severity is None

    # 3. 3-round monotonic 1-to-1 chain: R2 second finding cannot re-claim R0 ancestor already
    # succeeded by R1 (both Pass 1 origin_finding_id and Pass 2 similarity), while an unmatched
    # R0 finding absent in R1 CAN still match when reappearing in R2.
    chain_annotated = annotate_finding_deltas(
        {
            0: [
                _make_finding(
                    fid="p1-r0",
                    round_num=0,
                    severity=FindingSeverity.BLOCKER,
                    file_path="app/a.py",
                    title="Token signature validation bypassed",
                ),
                _make_finding(
                    fid="p2-r0",
                    round_num=0,
                    severity=FindingSeverity.BLOCKER,
                    file_path="app/b.py",
                    title="Memory leak in worker queue",
                ),
                _make_finding(
                    fid="reappear-r0",
                    round_num=0,
                    severity=FindingSeverity.MAJOR,
                    file_path="app/c.py",
                    title="Missing retry backoff on timeout",
                ),
            ],
            1: [
                _make_finding(
                    fid="p1-r1",
                    round_num=1,
                    severity=FindingSeverity.MAJOR,
                    file_path="app/a.py",
                    title="Token signature validation bypassed",
                    origin_finding_id="p1-r0",
                ),
                _make_finding(
                    fid="p2-r1",
                    round_num=1,
                    severity=FindingSeverity.MAJOR,
                    file_path="app/b.py",
                    title="Worker queue memory leak",
                ),
            ],
            2: [
                # Pass 1: continues p1-r1 -> matches p1-r1 (previous_severity=MAJOR)
                _make_finding(
                    fid="p1-r2-cont",
                    round_num=2,
                    severity=FindingSeverity.MAJOR,
                    file_path="app/a.py",
                    title="Token signature validation bypassed",
                    origin_finding_id="p1-r0",
                ),
                # Pass 1: second R2 finding citing same p1-r0 must NOT claim p1-r0 -> NEW!
                _make_finding(
                    fid="p1-r2-dup",
                    round_num=2,
                    severity=FindingSeverity.MAJOR,
                    file_path="app/a.py",
                    title="Additional auth check missing",
                    origin_finding_id="p1-r0",
                ),
                # Pass 2: continues p2-r1 -> matches p2-r1 (previous_severity=MAJOR)
                _make_finding(
                    fid="p2-r2-cont",
                    round_num=2,
                    severity=FindingSeverity.MAJOR,
                    file_path="app/b.py",
                    title="Worker queue memory leak",
                ),
                # Pass 2: second R2 finding with similar tokens must NOT claim p2-r0 -> NEW!
                _make_finding(
                    fid="p2-r2-dup",
                    round_num=2,
                    severity=FindingSeverity.MAJOR,
                    file_path="app/b.py",
                    title="Memory leak in worker queue",
                ),
                # Unmatched R0 finding absent in R1 reappears in R2 -> still matches reappear-r0!
                _make_finding(
                    fid="reappear-r2",
                    round_num=2,
                    severity=FindingSeverity.BLOCKER,
                    file_path="app/c.py",
                    title="Missing retry backoff on timeout",
                ),
            ],
        }
    )
    chain_by_id = {f.id: f for items in chain_annotated.values() for f in items}
    assert chain_by_id["p1-r2-cont"].delta == FindingDelta.RECURRED
    assert chain_by_id["p1-r2-cont"].previous_severity == FindingSeverity.MAJOR
    assert chain_by_id["p1-r2-dup"].delta == FindingDelta.NEW
    assert chain_by_id["p1-r2-dup"].previous_severity is None

    assert chain_by_id["p2-r2-cont"].delta == FindingDelta.RECURRED
    assert chain_by_id["p2-r2-cont"].previous_severity == FindingSeverity.MAJOR
    assert chain_by_id["p2-r2-dup"].delta == FindingDelta.NEW
    assert chain_by_id["p2-r2-dup"].previous_severity is None

    assert chain_by_id["reappear-r0"].delta == FindingDelta.OPEN
    assert chain_by_id["reappear-r2"].delta == FindingDelta.ESCALATED
    assert chain_by_id["reappear-r2"].previous_severity == FindingSeverity.MAJOR


def test_orca_imports_public_runner_protocol_without_private_codex_symbols() -> None:
    orca_src = Path("forgecruise/ade/orca.py").read_text(encoding="utf-8")
    assert "from forgecruise.runners._protocol import" in orca_src
    assert "from forgecruise.runners.codex import" not in orca_src


# ---------------------------------------------------------------------------
# 6. FIX-030: Below-handler transient HTTP transport retry & pre-send proofs
# ---------------------------------------------------------------------------

_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


class _FakeSocket:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _FakeBelowHandlerResponse:
    def __init__(
        self,
        status: int = 200,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        reason: str = "OK",
        read_error: BaseException | None = None,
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
        self._read_error = read_error
        self.closed = False

    def info(self) -> http.client.HTTPMessage:
        return self.headers

    def getcode(self) -> int:
        return self.status

    def geturl(self) -> str:
        return self.url

    def read(self, amt: int | None = None) -> bytes:
        if self._read_error is not None:
            raise self._read_error
        return self._stream.read() if amt is None else self._stream.read(amt)

    def readline(self, amt: int = -1) -> bytes:
        if self._read_error is not None:
            raise self._read_error
        return self._stream.readline(amt)

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> _FakeBelowHandlerResponse:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def _clear_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _PROXY_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def test_http_transport_retry_hop0_connect_failures_proxy_tunnel_and_max_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hop-0 connect() failures (refused, EAI_AGAIN, proxy 503 after CONNECT send) retry on POST."""
    _clear_proxy_env(monkeypatch)
    connect_calls = 0
    sent_chunks: list[bytes] = []
    sleeps: list[float] = []

    def fake_https_connect(conn: http.client.HTTPSConnection) -> None:
        nonlocal connect_calls
        assert isinstance(conn, _TrackedHTTPSConnection)
        connect_calls += 1
        if connect_calls == 1:
            raise ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
        if connect_calls == 2:
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        if connect_calls == 3:
            # Simulate proxy CONNECT tunnel write inside connect(), then 503 from proxy
            conn.sock = _FakeSocket()  # type: ignore[assignment]
            conn.send(b"CONNECT api.example.test:443 HTTP/1.1\r\n\r\n")
            raise OSError("Tunnel connection failed: 503 Service Unavailable")
        conn.sock = _FakeSocket()  # type: ignore[assignment]

    def fake_http_connect(conn: http.client.HTTPConnection) -> None:
        nonlocal connect_calls
        assert isinstance(conn, _TrackedHTTPConnection)
        connect_calls += 1
        if connect_calls == 1:
            raise ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
        conn.sock = _FakeSocket()  # type: ignore[assignment]

    def fake_send(conn: http.client.HTTPConnection, data: Any) -> None:
        assert isinstance(conn, (_TrackedHTTPConnection, _TrackedHTTPSConnection))
        sent_chunks.append(bytes(data))

    def fake_getresponse(conn: http.client.HTTPConnection) -> _FakeBelowHandlerResponse:
        assert isinstance(conn, (_TrackedHTTPConnection, _TrackedHTTPSConnection))
        return _FakeBelowHandlerResponse(status=200, body=b"X" * 64, headers={"X-Ok": "1"})

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", fake_https_connect)
    monkeypatch.setattr(http.client.HTTPConnection, "connect", fake_http_connect)
    monkeypatch.setattr(http.client.HTTPConnection, "send", fake_send)
    monkeypatch.setattr(http.client.HTTPConnection, "getresponse", fake_getresponse)

    resp = execute_http_with_retry(
        default_http_request,
        "POST",
        "https://api.example.test/v1/tokens",
        {"Accept": "application/json"},
        b'{"hello":"world"}',
        15,
        max_attempts=4,
        base_delay_sec=0.25,
        sleep_fn=sleeps.append,
        max_bytes=16,
    )
    assert resp.status == 200
    assert resp.body == b"X" * 16
    assert resp.headers.get("x-ok") == "1"
    assert connect_calls == 4
    assert sleeps == [0.25, 0.5, 1.0]
    assert any(chunk.startswith(b"CONNECT api.example.test:443") for chunk in sent_chunks)
    assert sum(1 for chunk in sent_chunks if chunk.startswith(b"POST ")) == 1

    # Also exercise plain HTTP (_TrackedHTTPHandler / _TrackedHTTPConnection) hop-0 retry
    connect_calls = 0
    sleeps.clear()
    http_resp = execute_http_with_retry(
        default_http_request,
        "POST",
        "http://api.example.test/v1/ping",
        {},
        b"ping",
        10,
        max_attempts=2,
        base_delay_sec=0.2,
        sleep_fn=sleeps.append,
        max_bytes=8,
    )
    assert http_resp.status == 200
    assert http_resp.body == b"X" * 8
    assert connect_calls == 2
    assert sleeps == [0.2]


def test_http_transport_late_errors_after_origin_send_fail_closed_on_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Identical errno values after origin send begins must NEVER replay POST."""
    _clear_proxy_env(monkeypatch)

    # (a) Headers sent, body send() raises OSError(ENETUNREACH)
    connect_calls = 0
    send_calls = 0
    sleeps: list[float] = []

    def fake_connect(conn: http.client.HTTPSConnection) -> None:
        nonlocal connect_calls
        assert isinstance(conn, _TrackedHTTPSConnection)
        connect_calls += 1
        conn.sock = _FakeSocket()  # type: ignore[assignment]

    def fake_send_fail_on_body(conn: http.client.HTTPConnection, data: Any) -> None:
        nonlocal send_calls
        send_calls += 1
        if send_calls == 2:
            raise OSError(errno.ENETUNREACH, "Network is unreachable")

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", fake_connect)
    monkeypatch.setattr(http.client.HTTPConnection, "send", fake_send_fail_on_body)

    with pytest.raises(_HttpTransportError) as exc_info:
        execute_http_with_retry(
            default_http_request,
            "POST",
            "https://api.example.test/v1/items",
            {"Content-Type": "application/json"},
            b'{"id": 1}',
            10,
            max_attempts=3,
            base_delay_sec=0.25,
            sleep_fn=sleeps.append,
        )
    assert exc_info.value.pre_send_first_hop is False
    assert connect_calls == 1
    assert send_calls == 2
    assert sleeps == []

    # (b) Headers + body sent completely, getresponse() raises OSError(EHOSTUNREACH)
    connect_calls = 0
    send_calls = 0
    sleeps.clear()

    def fake_send_ok(conn: http.client.HTTPConnection, data: Any) -> None:
        nonlocal send_calls
        send_calls += 1

    def fake_getresponse_unreachable(conn: http.client.HTTPConnection) -> Any:
        raise OSError(errno.EHOSTUNREACH, "No route to host")

    monkeypatch.setattr(http.client.HTTPConnection, "send", fake_send_ok)
    monkeypatch.setattr(http.client.HTTPConnection, "getresponse", fake_getresponse_unreachable)

    with pytest.raises(_HttpTransportError) as exc_info_resp:
        execute_http_with_retry(
            default_http_request,
            "POST",
            "https://api.example.test/v1/items",
            {"Content-Type": "application/json"},
            b'{"id": 2}',
            10,
            max_attempts=3,
            base_delay_sec=0.25,
            sleep_fn=sleeps.append,
        )
    assert exc_info_resp.value.pre_send_first_hop is False
    assert connect_calls == 1
    assert send_calls == 2
    assert sleeps == []


def test_http_transport_post_303_redirect_get_refused_fails_closed_without_post_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST -> 303 -> GET -> ConnectionRefusedError must NEVER replay POST."""
    _clear_proxy_env(monkeypatch)
    connect_calls = 0
    sent_methods: list[str] = []
    sleeps: list[float] = []

    def fake_connect(conn: http.client.HTTPSConnection) -> None:
        nonlocal connect_calls
        assert isinstance(conn, _TrackedHTTPSConnection)
        connect_calls += 1
        if connect_calls == 2:
            raise ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused on redirect")
        conn.sock = _FakeSocket()  # type: ignore[assignment]

    def fake_send(conn: http.client.HTTPConnection, data: Any) -> None:
        raw = bytes(data)
        if raw.startswith((b"POST ", b"GET ")):
            sent_methods.append(raw.split(b" ", 1)[0].decode("ascii"))

    def fake_getresponse(conn: http.client.HTTPConnection) -> _FakeBelowHandlerResponse:
        return _FakeBelowHandlerResponse(
            status=303,
            headers={"Location": "https://api.example.test/v1/result/1"},
            reason="See Other",
        )

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", fake_connect)
    monkeypatch.setattr(http.client.HTTPConnection, "send", fake_send)
    monkeypatch.setattr(http.client.HTTPConnection, "getresponse", fake_getresponse)

    with pytest.raises(_HttpTransportError) as exc_info:
        execute_http_with_retry(
            default_http_request,
            "POST",
            "https://api.example.test/v1/jobs",
            {},
            b'{"job":1}',
            10,
            max_attempts=3,
            base_delay_sec=0.25,
            sleep_fn=sleeps.append,
        )
    assert exc_info.value.pre_send_first_hop is False
    assert connect_calls == 2
    assert sent_methods == ["POST"]
    assert sleeps == []


def test_http_transport_custom_http_fn_propagating_marked_error_fails_closed_on_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Custom http_fn propagating a marked pre-send error must never replay POST."""
    _clear_proxy_env(monkeypatch)
    wrapper_calls = 0
    connect_calls = 0
    sleeps: list[float] = []

    def fake_connect(conn: http.client.HTTPSConnection) -> None:
        nonlocal connect_calls
        connect_calls += 1
        if connect_calls == 1:
            conn.sock = _FakeSocket()  # type: ignore[assignment]
            return
        raise ConnectionRefusedError(errno.ECONNREFUSED, "Second nested call refused")

    def fake_send(conn: http.client.HTTPConnection, data: Any) -> None:
        _ = (conn, data)

    def fake_getresponse(conn: http.client.HTTPConnection) -> _FakeBelowHandlerResponse:
        return _FakeBelowHandlerResponse(status=200, body=b'{"step":1}')

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", fake_connect)
    monkeypatch.setattr(http.client.HTTPConnection, "send", fake_send)
    monkeypatch.setattr(http.client.HTTPConnection, "getresponse", fake_getresponse)

    def custom_wrapper(
        method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: int
    ) -> HttpResponse:
        nonlocal wrapper_calls
        wrapper_calls += 1
        # Initial side-effecting call succeeds
        default_http_request(method, url, headers, body, timeout)
        # Second nested call fails pre-send and raises _HttpTransportError(pre_send_first_hop=True)
        return default_http_request(method, f"{url}/follow-up", headers, body, timeout)

    with pytest.raises(_HttpTransportError) as exc_info:
        execute_http_with_retry(
            custom_wrapper,
            "POST",
            "https://api.example.test/v1/composite",
            {},
            b"{}",
            10,
            max_attempts=3,
            base_delay_sec=0.25,
            sleep_fn=sleeps.append,
        )
    assert exc_info.value.pre_send_first_hop is True
    assert wrapper_calls == 1
    assert connect_calls == 2
    assert sleeps == []


@pytest.mark.parametrize(
    ("phase", "error_factory"),
    [
        ("getresponse", lambda: TimeoutError("timed out")),
        ("getresponse", lambda: ConnectionResetError(errno.ECONNRESET, "Connection reset by peer")),
        ("getresponse", lambda: http.client.RemoteDisconnected("Remote end closed connection")),
        ("connect", lambda: ssl.SSLEOFError("EOF occurred in violation of protocol")),
        ("body_read", lambda: http.client.IncompleteRead(b"partial", expected=100)),
    ],
)
def test_http_transport_post_connect_errors_retry_on_get_but_fail_closed_on_post(
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    error_factory: Any,
) -> None:
    """Post-connect errors retry on safe GET and never replay unsafe POST."""
    _clear_proxy_env(monkeypatch)

    for method, expect_retry in (("GET", True), ("POST", False)):
        state = {"connect_calls": 0}
        sleeps: list[float] = []

        def fake_connect(
            conn: http.client.HTTPSConnection,
            *,
            _state: dict[str, int] = state,
        ) -> None:
            _state["connect_calls"] += 1
            if phase == "connect" and _state["connect_calls"] == 1:
                raise error_factory()
            conn.sock = _FakeSocket()  # type: ignore[assignment]

        def fake_send(conn: http.client.HTTPConnection, data: Any) -> None:
            _ = (conn, data)

        def fake_getresponse(
            conn: http.client.HTTPConnection,
            *,
            _state: dict[str, int] = state,
        ) -> _FakeBelowHandlerResponse:
            if phase == "getresponse" and _state["connect_calls"] == 1:
                raise error_factory()
            if phase == "body_read" and _state["connect_calls"] == 1:
                return _FakeBelowHandlerResponse(status=200, read_error=error_factory())
            return _FakeBelowHandlerResponse(status=200, body=b"recovered")

        monkeypatch.setattr(http.client.HTTPSConnection, "connect", fake_connect)
        monkeypatch.setattr(http.client.HTTPConnection, "send", fake_send)
        monkeypatch.setattr(http.client.HTTPConnection, "getresponse", fake_getresponse)

        if expect_retry:
            resp = execute_http_with_retry(
                default_http_request,
                method,
                "https://api.example.test/v1/resource",
                {},
                None,
                10,
                max_attempts=3,
                base_delay_sec=0.25,
                sleep_fn=sleeps.append,
            )
            assert resp.status == 200
            assert resp.body == b"recovered"
            assert state["connect_calls"] == 2
            assert sleeps == [0.25]
        else:
            with pytest.raises(_HttpTransportError) as exc_info:
                execute_http_with_retry(
                    default_http_request,
                    method,
                    "https://api.example.test/v1/resource",
                    {},
                    b"{}",
                    10,
                    max_attempts=3,
                    base_delay_sec=0.25,
                    sleep_fn=sleeps.append,
                )
            assert exc_info.value.pre_send_first_hop is False
            assert state["connect_calls"] == 1
            assert sleeps == []


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: ssl.SSLCertVerificationError("certificate verify failed"),
        lambda: ssl.SSLError("WRONG_VERSION_NUMBER"),
        lambda: socket.gaierror(socket.EAI_NONAME, "Name or service not known"),
        lambda: OSError("Tunnel connection failed: 407 Proxy Authentication Required"),
        lambda: FileNotFoundError(errno.ENOENT, "No such file or directory"),
    ],
)
def test_http_transport_non_retryable_errors_fail_fast_on_get_and_post(
    monkeypatch: pytest.MonkeyPatch,
    error_factory: Any,
) -> None:
    """Permanent SSL, DNS, proxy 407, and filesystem errors never retry on GET or POST."""
    _clear_proxy_env(monkeypatch)

    for method in ("GET", "POST"):
        connect_calls = 0
        sleeps: list[float] = []

        def fake_connect(conn: http.client.HTTPSConnection) -> None:
            nonlocal connect_calls
            connect_calls += 1
            raise error_factory()

        monkeypatch.setattr(http.client.HTTPSConnection, "connect", fake_connect)

        with pytest.raises(_HttpTransportError) as exc_info:
            execute_http_with_retry(
                default_http_request,
                method,
                "https://api.example.test/v1/resource",
                {},
                None if method == "GET" else b"{}",
                10,
                max_attempts=3,
                base_delay_sec=0.25,
                sleep_fn=sleeps.append,
            )
        assert exc_info.value.pre_send_first_hop is False
        assert connect_calls == 1
        assert sleeps == []


def test_http_transport_non_retryable_direct_http_error_and_causeless_git_host_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct HTTPError and causeless GitHostError (SSRF/redirect or domain) never retry."""
    _clear_proxy_env(monkeypatch)

    for method in ("GET", "POST"):
        # 1. urllib.error.HTTPError raised directly by a custom http_fn
        calls = 0
        sleeps: list[float] = []

        def raises_http_error(
            _m: str, _u: str, _h: dict[str, str], _b: bytes | None, _t: int
        ) -> HttpResponse:
            nonlocal calls
            calls += 1
            raise urllib.error.HTTPError(
                "https://api.example.test/v1/x",
                503,
                "Service Unavailable",
                http.client.HTTPMessage(),
                None,
            )

        with pytest.raises(urllib.error.HTTPError):
            execute_http_with_retry(
                raises_http_error,
                method,
                "https://api.example.test/v1/x",
                {},
                None,
                10,
                max_attempts=3,
                base_delay_sec=0.25,
                sleep_fn=sleeps.append,
            )
        assert calls == 1
        assert sleeps == []

        # 2. GitHostError with __cause__ is None (e.g. SSRF / redirect policy block)
        connect_calls = 0
        sleeps.clear()

        def fake_connect(conn: http.client.HTTPSConnection) -> None:
            nonlocal connect_calls
            connect_calls += 1
            conn.sock = _FakeSocket()  # type: ignore[assignment]

        def fake_send(conn: http.client.HTTPConnection, data: Any) -> None:
            _ = (conn, data)

        def fake_getresponse(conn: http.client.HTTPConnection) -> _FakeBelowHandlerResponse:
            return _FakeBelowHandlerResponse(
                status=302,
                headers={"Location": "ftp://evil.example.net/secret"},
                reason="Found",
            )

        monkeypatch.setattr(http.client.HTTPSConnection, "connect", fake_connect)
        monkeypatch.setattr(http.client.HTTPConnection, "send", fake_send)
        monkeypatch.setattr(http.client.HTTPConnection, "getresponse", fake_getresponse)

        with pytest.raises(GitHostError, match="Blocked unsafe URL") as block_exc:
            execute_http_with_retry(
                default_http_request,
                method,
                "https://api.example.test/v1/redirect-ssrf",
                {},
                None if method == "GET" else b"{}",
                10,
                max_attempts=3,
                base_delay_sec=0.25,
                sleep_fn=sleeps.append,
            )
        assert block_exc.value.__cause__ is None
        assert connect_calls == 1
        assert sleeps == []

        # 3. Direct causeless GitHostError from custom http_fn (e.g. domain/JSON error)
        custom_calls = 0
        sleeps.clear()

        def raises_causeless_git_host_error(
            _m: str, _u: str, _h: dict[str, str], _b: bytes | None, _t: int
        ) -> HttpResponse:
            nonlocal custom_calls
            custom_calls += 1
            raise GitHostError("Invalid JSON payload")

        with pytest.raises(GitHostError, match="Invalid JSON payload") as domain_exc:
            execute_http_with_retry(
                raises_causeless_git_host_error,
                method,
                "https://api.example.test/v1/domain-error",
                {},
                None,
                10,
                max_attempts=3,
                base_delay_sec=0.25,
                sleep_fn=sleeps.append,
            )
        assert domain_exc.value.__cause__ is None
        assert custom_calls == 1
        assert sleeps == []


def test_http_error_body_incomplete_read_preserves_status_and_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTPError body IncompleteRead preserves status, partial body, and Retry-After."""
    _clear_proxy_env(monkeypatch)

    # (a) 403 with IncompleteRead -> preserves status == 403, partial body, zero retry on GET
    connect_calls = 0
    sleeps: list[float] = []

    def fake_connect(conn: http.client.HTTPSConnection) -> None:
        nonlocal connect_calls
        connect_calls += 1
        conn.sock = _FakeSocket()  # type: ignore[assignment]

    def fake_send(conn: http.client.HTTPConnection, data: Any) -> None:
        _ = (conn, data)

    def fake_getresponse_403(conn: http.client.HTTPConnection) -> _FakeBelowHandlerResponse:
        return _FakeBelowHandlerResponse(
            status=403,
            reason="Forbidden",
            headers={"X-Deny": "yes"},
            read_error=http.client.IncompleteRead(b"forbidden-partial", expected=100),
        )

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", fake_connect)
    monkeypatch.setattr(http.client.HTTPConnection, "send", fake_send)
    monkeypatch.setattr(http.client.HTTPConnection, "getresponse", fake_getresponse_403)

    resp_403 = execute_http_with_retry(
        default_http_request,
        "GET",
        "https://api.example.test/v1/secret",
        {},
        None,
        10,
        max_attempts=3,
        base_delay_sec=0.25,
        sleep_fn=sleeps.append,
    )
    assert resp_403.status == 403
    assert resp_403.body == b"forbidden-partial"
    assert resp_403.headers.get("x-deny") == "yes"
    assert connect_calls == 1
    assert sleeps == []

    # (b) 429 with Retry-After + IncompleteRead -> preserves 429 & Retry-After, honors Retry-After
    connect_calls = 0
    sleeps.clear()

    def fake_getresponse_429_then_200(
        conn: http.client.HTTPConnection,
    ) -> _FakeBelowHandlerResponse:
        if connect_calls == 1:
            return _FakeBelowHandlerResponse(
                status=429,
                reason="Too Many Requests",
                headers={"Retry-After": "1.75"},
                read_error=http.client.IncompleteRead(b"rate-limited", expected=100),
            )
        return _FakeBelowHandlerResponse(status=200, body=b"ok-after-429")

    monkeypatch.setattr(http.client.HTTPConnection, "getresponse", fake_getresponse_429_then_200)

    resp_429_ok = execute_http_with_retry(
        default_http_request,
        "GET",
        "https://api.example.test/v1/limited",
        {},
        None,
        10,
        max_attempts=3,
        base_delay_sec=0.25,
        sleep_fn=sleeps.append,
    )
    assert resp_429_ok.status == 200
    assert resp_429_ok.body == b"ok-after-429"
    assert connect_calls == 2
    assert sleeps == [1.75]


def test_http_transport_and_status_share_single_max_attempts_budget_and_dynamic_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mixed transport/status retries share max_attempts and resolve time.sleep dynamically."""
    _clear_proxy_env(monkeypatch)
    dynamic_sleeps: list[float] = []
    monkeypatch.setattr("forgecruise.hosts._common.time.sleep", dynamic_sleeps.append)

    # (a) Recovery within shared budget of 3: refused -> HTTP 503 -> HTTP 200
    connect_calls = 0

    def fake_connect_recover(conn: http.client.HTTPSConnection) -> None:
        nonlocal connect_calls
        connect_calls += 1
        if connect_calls == 1:
            raise ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
        conn.sock = _FakeSocket()  # type: ignore[assignment]

    def fake_send(conn: http.client.HTTPConnection, data: Any) -> None:
        _ = (conn, data)

    def fake_getresponse_recover(conn: http.client.HTTPConnection) -> _FakeBelowHandlerResponse:
        if connect_calls == 2:
            return _FakeBelowHandlerResponse(status=503, body=b"unavailable", reason="Unavailable")
        return _FakeBelowHandlerResponse(status=200, body=b"recovered")

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", fake_connect_recover)
    monkeypatch.setattr(http.client.HTTPConnection, "send", fake_send)
    monkeypatch.setattr(http.client.HTTPConnection, "getresponse", fake_getresponse_recover)

    resp = execute_http_with_retry(
        default_http_request,
        "POST",
        "https://api.example.test/v1/mixed",
        {},
        b"{}",
        10,
        max_attempts=3,
        base_delay_sec=0.25,
    )
    assert resp.status == 200
    assert resp.body == b"recovered"
    assert connect_calls == 3
    assert dynamic_sleeps == [0.25, 0.5]

    # (b) Exhaustion at max_attempts=3 (ends on HTTP 502)
    connect_calls = 0
    dynamic_sleeps.clear()

    def fake_getresponse_exhaust_status(
        conn: http.client.HTTPConnection,
    ) -> _FakeBelowHandlerResponse:
        if connect_calls == 2:
            return _FakeBelowHandlerResponse(status=503, body=b"503", reason="Unavailable")
        return _FakeBelowHandlerResponse(status=502, body=b"502", reason="Bad Gateway")

    monkeypatch.setattr(http.client.HTTPConnection, "getresponse", fake_getresponse_exhaust_status)

    resp_exhausted = execute_http_with_retry(
        default_http_request,
        "POST",
        "https://api.example.test/v1/mixed",
        {},
        b"{}",
        10,
        max_attempts=3,
        base_delay_sec=0.25,
    )
    assert resp_exhausted.status == 502
    assert connect_calls == 3
    assert dynamic_sleeps == [0.25, 0.5]

    # (c) Exhaustion at max_attempts=3 (ends on transport error after 503)
    connect_calls = 0
    dynamic_sleeps.clear()

    def fake_connect_exhaust_transport(conn: http.client.HTTPSConnection) -> None:
        nonlocal connect_calls
        connect_calls += 1
        if connect_calls >= 2:
            raise ConnectionRefusedError(errno.ECONNREFUSED, "Still down")
        conn.sock = _FakeSocket()  # type: ignore[assignment]

    def fake_getresponse_503(conn: http.client.HTTPConnection) -> _FakeBelowHandlerResponse:
        return _FakeBelowHandlerResponse(status=503, body=b"503", reason="Unavailable")

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", fake_connect_exhaust_transport)
    monkeypatch.setattr(http.client.HTTPConnection, "getresponse", fake_getresponse_503)

    with pytest.raises(GitHostError, match="Still down"):
        execute_http_with_retry(
            default_http_request,
            "POST",
            "https://api.example.test/v1/mixed",
            {},
            b"{}",
            10,
            max_attempts=3,
            base_delay_sec=0.25,
        )
    assert connect_calls == 3
    assert dynamic_sleeps == [0.25, 0.5]


def test_github_and_gitlab_rollup_protocol_exact_self_context_pending_isolation() -> None:
    # --- GitHub ---
    # 1. Exact StatusContext.context PENDING ignored -> preserves empty-set PASSED
    gh_st, gh_summary = _rollup_checks(
        [{"__typename": "StatusContext", "context": "forgecruise/verify", "state": "PENDING"}],
        ignored_pending_status_contexts=("forgecruise/verify",),
    )
    assert gh_st == CheckStatus.PASSED
    assert gh_summary == "No status checks configured"

    # 2. CheckRun with identical name -> NEVER ignored!
    gh_cr, _ = _rollup_checks(
        [
            {
                "__typename": "CheckRun",
                "name": "forgecruise/verify",
                "status": "IN_PROGRESS",
                "conclusion": "",
            }
        ],
        ignored_pending_status_contexts=("forgecruise/verify",),
    )
    assert gh_cr == CheckStatus.PENDING

    # 3. StatusContext FAILURE / ERROR / EXPECTED / unknown -> NEVER ignored
    for bad_state, expected in (
        ("FAILURE", CheckStatus.FAILED),
        ("ERROR", CheckStatus.FAILED),
        ("EXPECTED", CheckStatus.PENDING),
        ("UNKNOWN_STATE", CheckStatus.PENDING),
    ):
        st_bad, _ = _rollup_checks(
            [{"__typename": "StatusContext", "context": "forgecruise/verify", "state": bad_state}],
            ignored_pending_status_contexts=("forgecruise/verify",),
        )
        assert st_bad == expected

    # 4. External StatusContext PENDING -> NEVER ignored
    gh_ext, _ = _rollup_checks(
        [
            {"__typename": "StatusContext", "context": "forgecruise/verify", "state": "PENDING"},
            {"__typename": "StatusContext", "context": "ci/build", "state": "PENDING"},
        ],
        ignored_pending_status_contexts=("forgecruise/verify",),
    )
    assert gh_ext == CheckStatus.PENDING

    # --- GitLab ---
    # 1. Deduplicates by latest id FIRST: older pending + newer failed -> FAILED (NOT ignored)
    gl_dedup_fail, _ = _rollup_gitlab_checks(
        None,
        [
            {"id": 10, "name": "forgecruise/verify", "status": "pending"},
            {"id": 11, "name": "forgecruise/verify", "status": "failed"},
        ],
        ignored_pending_status_contexts=("forgecruise/verify",),
    )
    assert gl_dedup_fail == CheckStatus.FAILED

    # 2. Older failed + newer pending -> latest id is pending -> ignored (empty-set PASSED)
    gl_dedup_pend, gl_summary = _rollup_gitlab_checks(
        None,
        [
            {"id": 10, "name": "forgecruise/verify", "status": "failed"},
            {"id": 12, "name": "forgecruise/verify", "status": "pending"},
        ],
        ignored_pending_status_contexts=("forgecruise/verify",),
    )
    assert gl_dedup_pend == CheckStatus.PASSED
    assert gl_summary == "No status checks configured"

    # 3. Independent head_pipeline in running/pending -> NEVER ignored
    gl_pipe, _ = _rollup_gitlab_checks(
        {"id": 99, "status": "running"},
        [{"id": 12, "name": "forgecruise/verify", "status": "pending"}],
        ignored_pending_status_contexts=("forgecruise/verify",),
    )
    assert gl_pipe == CheckStatus.PENDING

    # 4. Unknown status & status_error -> NEVER ignored
    gl_unknown, _ = _rollup_gitlab_checks(
        None,
        [{"id": 12, "name": "forgecruise/verify", "status": "created"}],
        ignored_pending_status_contexts=("forgecruise/verify",),
    )
    assert gl_unknown == CheckStatus.PENDING

    gl_err, _ = _rollup_gitlab_checks(
        None,
        [{"id": 12, "name": "forgecruise/verify", "status": "pending"}],
        status_error="commit statuses unavailable (HTTP 503)",
        ignored_pending_status_contexts=("forgecruise/verify",),
    )
    assert gl_err == CheckStatus.PENDING


# ---------------------------------------------------------------------------
# FIX-044: Line-output `git merge-tree --write-tree` classification
# ---------------------------------------------------------------------------


def test_classify_merge_tree_write_result_cases() -> None:
    sha1 = "a" * 40
    sha256 = "b" * 64

    clean_sha1 = classify_merge_tree_write_result(0, f"{sha1}\n", "")
    assert clean_sha1.status == "clean"
    assert clean_sha1.tree_oid == sha1
    assert clean_sha1.unsupported_merge_base is False

    clean_sha256 = classify_merge_tree_write_result(0, f"{sha256}\r\nextra line\n", "")
    assert clean_sha256.status == "clean"
    assert clean_sha256.tree_oid == sha256

    empty_zero = classify_merge_tree_write_result(0, "   \n", "")
    assert empty_zero.status == "error"
    assert empty_zero.tree_oid is None
    assert "without producing a valid tree OID" in empty_zero.detail

    token = "ghp_" + "9" * 36
    malformed_zero = classify_merge_tree_write_result(0, f"not-an-oid-{token}\n", "")
    assert malformed_zero.status == "error"
    assert malformed_zero.tree_oid is None
    assert "malformed tree OID" in malformed_zero.detail
    assert token not in malformed_zero.detail

    conflict = classify_merge_tree_write_result(
        1,
        f"{sha1}\napp/service.py\n\nCONFLICT (content): Merge conflict in app/service.py\n",
        "",
    )
    assert conflict.status == "conflict"
    assert conflict.tree_oid == sha1
    assert "CONFLICT (content)" in conflict.detail
    assert conflict.unsupported_merge_base is False

    err_128 = classify_merge_tree_write_result(
        128,
        "ignored stdout\n",
        "warning: benign\nfatal: bad object deadbeef\n",
    )
    assert err_128.status == "error"
    assert "exit 128" in err_128.detail
    assert "fatal: bad object deadbeef" in err_128.detail
    assert err_128.unsupported_merge_base is False
    assert "Git 2.40+" not in err_128.detail

    err_128_stdout_fallback = classify_merge_tree_write_result(
        128,
        "fatal: stdout-only failure\n",
        "   \n",
    )
    assert err_128_stdout_fallback.status == "error"
    assert "exit 128" in err_128_stdout_fallback.detail
    assert "fatal: stdout-only failure" in err_128_stdout_fallback.detail

    err_unsupported_129 = classify_merge_tree_write_result(
        129,
        "",
        "error: unknown option `merge-base'\n"
        "usage: git merge-tree [--write-tree] [<options>] <branch1> <branch2>\n",
    )
    assert err_unsupported_129.status == "error"
    assert err_unsupported_129.unsupported_merge_base is True
    assert "exit 129" in err_unsupported_129.detail
    assert "Git 2.40+" in err_unsupported_129.detail
    assert "'squash'" in err_unsupported_129.detail
    assert "'merge'" in err_unsupported_129.detail

    # Unrelated 129 whose usage text still lists `--[no-]merge-base` MUST NOT be misclassified.
    err_unrelated_129 = classify_merge_tree_write_result(
        129,
        "",
        "error: unknown option `bogus-flag'\n"
        "usage: git merge-tree [--write-tree] [<options>] <branch1> <branch2>\n"
        "    --[no-]merge-base <commit>\n"
        "                          specify a merge-base for the merge\n",
    )
    assert err_unrelated_129.status == "error"
    assert err_unrelated_129.unsupported_merge_base is False
    assert "exit 129" in err_unrelated_129.detail
    assert "bogus-flag" in err_unrelated_129.detail
    assert "Git 2.40+" not in err_unrelated_129.detail

    # Missing value for `--merge-base` proves option IS supported, not missing.
    err_missing_val_129 = classify_merge_tree_write_result(
        129,
        "",
        "error: option `merge-base' requires a value\n",
    )
    assert err_missing_val_129.status == "error"
    assert err_missing_val_129.unsupported_merge_base is False
    assert "Git 2.40+" not in err_missing_val_129.detail

    # Signal exit (negative returncode)
    err_signal = classify_merge_tree_write_result(-9, "", "")
    assert err_signal.status == "error"
    assert "exit -9" in err_signal.detail
    assert err_signal.unsupported_merge_base is False

    # Redaction MUST happen before truncation so tokens crossing the byte cap never leak.
    boundary_secret = "ghp_" + "7" * 36
    long_stderr = f"fatal: {'x' * 380} {boundary_secret} trailing\n"
    err_redacted = classify_merge_tree_write_result(128, "", long_stderr)
    assert err_redacted.status == "error"
    assert "ghp_777" not in err_redacted.detail
    assert boundary_secret not in err_redacted.detail


def test_local_git_adapter_merge_tree_errors_vs_conflicts_without_ref_mutation(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    adapter = LocalGitAdapter(temp_repo, runtime_store)

    def _git(args: list[str]) -> str:
        return adapter._run_git(args).stdout.strip()

    base_sha = _git(["rev-parse", "refs/heads/main"])
    _git(["checkout", "-b", "fc/fix-044-branch", "main"])
    (temp_repo / "app_feature.txt").write_text("feature line\n", encoding="utf-8")
    _git(["add", "app_feature.txt"])
    _git(["commit", "-m", "feat: add feature file"])
    branch_sha = _git(["rev-parse", "HEAD"])
    _git(["checkout", "main"])

    spec = _sample_spec()
    pr = adapter.ensure_pull_request(
        spec=spec,
        branch_name="fc/fix-044-branch",
        target_branch="main",
        head_sha=branch_sha,
        body="FIX-044 test PR",
    )

    real_run_git = adapter._run_git
    injected: list[subprocess.CompletedProcess[str]] = []

    def _stub_run_git(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "merge-tree" and injected:
            return injected.pop(0)
        return real_run_git(args, **kwargs)

    adapter._run_git = _stub_run_git  # type: ignore[method-assign]

    # 1. Rebase path: real conflict (1), unsupported --merge-base (129), unrelated 129, 128, bad 0
    rebase_cases = [
        (
            subprocess.CompletedProcess(
                ["merge-tree"], 1, f"{'c' * 40}\nCONFLICT (content): Merge conflict in f.py\n", ""
            ),
            ("Rebase conflict", "CONFLICT (content)"),
            ("Git 2.40+",),
        ),
        (
            subprocess.CompletedProcess(
                ["merge-tree"],
                129,
                "",
                "error: unknown option `merge-base'\n"
                "usage: git merge-tree [--write-tree] [<options>] <branch1> <branch2>\n",
            ),
            ("Rebase replay failed", "exit 129", "Git 2.40+", "'squash'"),
            ("conflict",),
        ),
        (
            subprocess.CompletedProcess(
                ["merge-tree"],
                129,
                "",
                "error: unknown option `bogus-opt'\n"
                "usage: git merge-tree [--write-tree] [<options>] <branch1> <branch2>\n"
                "    --[no-]merge-base <commit>\n",
            ),
            ("Rebase replay failed", "exit 129", "bogus-opt"),
            ("Git 2.40+", "conflict"),
        ),
        (
            subprocess.CompletedProcess(["merge-tree"], 128, "", "fatal: bad object deadbeef\n"),
            ("Rebase replay failed", "exit 128", "fatal: bad object deadbeef"),
            ("conflict", "Git 2.40+"),
        ),
        (
            subprocess.CompletedProcess(["merge-tree"], 0, "not-a-valid-oid\n", ""),
            ("Rebase replay failed", "malformed tree OID"),
            ("conflict",),
        ),
    ]
    for fake_proc, expected_substrings, forbidden_substrings in rebase_cases:
        injected.append(fake_proc)
        with pytest.raises(LocalGitError) as exc_info:
            adapter.merge_pull_request(
                pr_number=pr.number,
                target_branch="main",
                commit_title="feat: rebase test",
                merge_strategy=MergeStrategy.REBASE,
            )
        msg = str(exc_info.value)
        for sub in expected_substrings:
            assert sub in msg, f"Expected {sub!r} in {msg!r}"
        for forbidden in forbidden_substrings:
            assert forbidden.lower() not in msg.lower(), f"Unexpected {forbidden!r} in {msg!r}"
        assert _git(["rev-parse", "refs/heads/main"]) == base_sha

    # 2. Squash/Merge path: conflict (1), 128, malformed 0 -> zero ref mutation
    for strategy in (MergeStrategy.SQUASH, MergeStrategy.MERGE):
        squash_cases = [
            (
                subprocess.CompletedProcess(
                    ["merge-tree"], 1, f"{'d' * 40}\nCONFLICT (content): Merge conflict\n", ""
                ),
                ("Merge conflict", "CONFLICT (content)"),
                (),
            ),
            (
                subprocess.CompletedProcess(
                    ["merge-tree"], 128, "", "fatal: unable to read tree\n"
                ),
                ("Merge failed", "exit 128", "fatal: unable to read tree"),
                ("conflict",),
            ),
            (
                subprocess.CompletedProcess(["merge-tree"], 0, "", ""),
                ("Merge failed", "without producing a valid tree OID"),
                ("conflict",),
            ),
        ]
        for fake_proc, expected_substrings, forbidden_substrings in squash_cases:
            injected.append(fake_proc)
            with pytest.raises(LocalGitError) as exc_info:
                adapter.merge_pull_request(
                    pr_number=pr.number,
                    target_branch="main",
                    commit_title="feat: squash/merge test",
                    merge_strategy=strategy,
                )
            msg = str(exc_info.value)
            for sub in expected_substrings:
                assert sub in msg, f"Expected {sub!r} in {msg!r}"
            for forbidden in forbidden_substrings:
                assert forbidden.lower() not in msg.lower(), f"Unexpected {forbidden!r} in {msg!r}"
            assert _git(["rev-parse", "refs/heads/main"]) == base_sha
