"""Regression tests for FEAT-062: squash_ff_only, ApprovalPolicyConfig, and Bitbucket reviewers."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from forgecruise.cli.main import app as cli_app
from forgecruise.config import (
    ApprovalPolicyConfig,
    GitHubAppConfig,
    HostAuthConfig,
    HostKind,
    ProjectConfig,
    WorkspaceContext,
    WorkspaceMode,
)
from forgecruise.factory import build_host
from forgecruise.hosts._common import (
    GitHostError,
    HttpResponse,
    NormalizedReviewerVerdict,
    evaluate_pr_approval,
)
from forgecruise.hosts.bitbucket import BitbucketAdapter
from forgecruise.hosts.bitbucket_cloud import BitbucketCloudAdapter, _is_cloud_pr_approved
from forgecruise.hosts.bitbucket_server import BitbucketServerAdapter, _is_server_pr_approved
from forgecruise.hosts.github import (
    _OPEN_PRS_GRAPHQL_QUERY,
    _PR_BY_NUMBER_GRAPHQL_QUERY,
    GitHubAppTokenProvider,
    GitHubCLIAdapter,
    _parse_gh_pr_payload,
)
from forgecruise.hosts.gitlab import GitLabAdapter, _is_gitlab_mr_approved
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    MergeStrategy,
    PullRequestState,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.store import RuntimeStore
from typer.testing import CliRunner


def _json_resp(data: Any, status: int = 200) -> HttpResponse:
    return HttpResponse(status=status, body=json.dumps(data).encode("utf-8"))


def _sample_spec(*, reviewers: list[str] | None = None) -> SpecContract:
    return SpecContract(
        id="FEAT-062",
        slug="bitbucket-squash-ff-only",
        title="Bitbucket squash-ff-only and approval policy",
        kind=SpecKind.FEAT,
        status=SpecStatus.ACTIVE,
        target_branch="main",
        reviewers=reviewers or [],
        body_markdown="## Goal\nSupport squash-ff-only and approval policy.\n",
    )


# ---------------------------------------------------------------------------
# 1. MergeStrategy.SQUASH_FF_ONLY: Bitbucket Server vs fail-closed hosts
# ---------------------------------------------------------------------------


def test_bitbucket_server_merge_strategy_squash_ff_only_and_preserved_strategies(
    tmp_path: Path,
) -> None:
    host_auth = HostAuthConfig(
        provider="bitbucket",
        flavor="server",
        api_base_url="https://bitbucket.example.test",
        project_key="ENG",
        repo_slug="payments",
        token_env="BB_BOT",
    )
    expected_strategies = [
        (MergeStrategy.SQUASH_FF_ONLY, "squash-ff-only"),
        (MergeStrategy.SQUASH, "squash"),
        (MergeStrategy.MERGE, "merge-commit"),
        (MergeStrategy.REBASE, "rebase-ff-only"),
    ]

    for strategy, expected_id in expected_strategies:
        merge_payloads: list[dict[str, Any]] = []

        def fake_http(
            method: str,
            url: str,
            _headers: dict[str, str],
            body: bytes | None,
            _timeout: int,
            _captured: list[dict[str, Any]] = merge_payloads,
        ) -> HttpResponse:
            parsed = json.loads(body.decode("utf-8")) if body else None
            if url.endswith("/pull-requests/12") and method == "GET":
                return _json_resp(
                    {
                        "id": 12,
                        "version": 3,
                        "state": "OPEN",
                        "fromRef": {
                            "id": "refs/heads/fc/FEAT-062",
                            "displayId": "fc/FEAT-062",
                            "latestCommit": "1111aaaa",
                            "repository": {"id": 9},
                        },
                        "toRef": {
                            "id": "refs/heads/main",
                            "displayId": "main",
                            "repository": {"id": 9},
                        },
                    }
                )
            if "/pull-requests/12/merge?version=3" in url and method == "POST":
                assert isinstance(parsed, dict)
                _captured.append(parsed)
                return _json_resp(
                    {
                        "id": 12,
                        "state": "MERGED",
                        "properties": {"mergeCommit": {"id": "deadbeef1234"}},
                    }
                )
            raise AssertionError(f"Unexpected HTTP call: {method} {url}")

        adapter = BitbucketServerAdapter(
            tmp_path,
            host_auth=host_auth,
            push_branch=False,
            http_fn=fake_http,
            env={"BB_BOT": "BBDC-token-123"},
        )
        sha = adapter.merge_pull_request(
            pr_number=12,
            target_branch="main",
            commit_title="feat: land PR",
            merge_strategy=strategy,
            delete_source_branch=False,
            expected_head_sha="1111aaaa",
        )
        assert sha == "deadbeef1234"
        assert len(merge_payloads) == 1
        assert merge_payloads[0]["strategyId"] == expected_id
        assert "reviewers" not in merge_payloads[0]


def test_unsupported_hosts_reject_squash_ff_only_before_any_side_effects(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    # 1. GitHubCLIAdapter: fails closed with zero subprocess calls
    gh_calls: list[list[str]] = []

    def fail_if_called_subproc(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        gh_calls.append(list(argv))
        raise AssertionError(f"Must not run subprocess for unsupported strategy: {argv}")

    gh_adapter = GitHubCLIAdapter(temp_repo, runner_fn=fail_if_called_subproc)
    with pytest.raises(GitHostError, match="squash_ff_only"):
        gh_adapter.merge_pull_request(
            pr_number=1,
            target_branch="main",
            commit_title="feat: test",
            merge_strategy=MergeStrategy.SQUASH_FF_ONLY,
        )
    assert gh_calls == []

    # 2. GitLabAdapter: fails closed with zero HTTP or git calls
    gl_http_calls: list[str] = []

    def fail_if_called_http(method: str, url: str, *_args: Any, **_kw: Any) -> HttpResponse:
        gl_http_calls.append(f"{method} {url}")
        raise AssertionError(f"Must not execute HTTP call: {method} {url}")

    gl_adapter = GitLabAdapter(
        temp_repo,
        host_auth=HostAuthConfig(
            provider="gitlab", namespace="org", repo_slug="app", token_env="GL_BOT"
        ),
        http_fn=fail_if_called_http,
        runner_fn=fail_if_called_subproc,
        env={"GL_BOT": "glpat-123"},
    )
    with pytest.raises(GitHostError, match="squash_ff_only"):
        gl_adapter.merge_pull_request(
            pr_number=2,
            target_branch="main",
            commit_title="feat: test",
            merge_strategy=MergeStrategy.SQUASH_FF_ONLY,
        )
    assert gl_http_calls == []
    assert gh_calls == []

    # 3. BitbucketCloudAdapter (directly and via BitbucketAdapter): zero HTTP or git calls
    bb_cloud = BitbucketAdapter(
        temp_repo,
        host_auth=HostAuthConfig(
            provider="bitbucket",
            flavor="cloud",
            namespace="acme",
            repo_slug="api",
            token_env="BB_BOT",
        ),
        http_fn=fail_if_called_http,
        runner_fn=fail_if_called_subproc,
        env={"BB_BOT": "ATBB-123"},
    )
    assert isinstance(bb_cloud.delegate, BitbucketCloudAdapter)
    with pytest.raises(GitHostError, match="squash_ff_only"):
        bb_cloud.merge_pull_request(
            pr_number=3,
            target_branch="main",
            commit_title="feat: test",
            merge_strategy=MergeStrategy.SQUASH_FF_ONLY,
        )
    assert gl_http_calls == []
    assert gh_calls == []

    # 4. LocalGitAdapter: fails closed before any Git or SQLite mutation
    local_adapter = LocalGitAdapter(temp_repo, runtime_store)
    head_before = local_adapter._run_git(["rev-parse", "refs/heads/main"]).stdout.strip()
    local_adapter.ensure_branch(branch_name="fc/FEAT-062", base_branch="main")
    pr = local_adapter.ensure_pull_request(
        spec=_sample_spec(),
        branch_name="fc/FEAT-062",
        target_branch="main",
        head_sha=head_before,
        body="local test",
    )
    with pytest.raises(GitHostError, match="squash_ff_only"):
        local_adapter.merge_pull_request(
            pr_number=pr.number,
            target_branch="main",
            commit_title="feat: test",
            merge_strategy=MergeStrategy.SQUASH_FF_ONLY,
        )
    assert local_adapter._run_git(["rev-parse", "refs/heads/main"]).stdout.strip() == head_before
    refreshed = local_adapter.get_pull_request(branch_name="fc/FEAT-062", pr_number=pr.number)
    assert refreshed is not None and refreshed.state == PullRequestState.OPEN
    # Branch still exists (not deleted)
    assert (
        local_adapter._run_git(["rev-parse", "--verify", "refs/heads/fc/FEAT-062"]).returncode == 0
    )


def test_cli_spec_promote_help_documents_squash_ff_only() -> None:
    runner = CliRunner()
    result = runner.invoke(cli_app, ["spec", "promote", "--help"])
    assert result.exit_code == 0
    assert "squash_ff_only" in result.output


# ---------------------------------------------------------------------------
# 2. Pure evaluate_pr_approval & NormalizedReviewerVerdict
# ---------------------------------------------------------------------------


def test_evaluate_pr_approval_enforces_identity_bots_ambiguity_and_unconditional_vetoes() -> None:
    # Default policy: any non-bot canonical actor satisfies
    assert (
        evaluate_pr_approval([NormalizedReviewerVerdict(actors=("alice",), approved=True)]) is True
    )

    # Missing, empty, or ambiguous positive actors fail closed
    assert evaluate_pr_approval([NormalizedReviewerVerdict(actors=(), approved=True)]) is False
    assert (
        evaluate_pr_approval([NormalizedReviewerVerdict(actors=("   ", ""), approved=True)])
        is False
    )
    assert (
        evaluate_pr_approval(
            [NormalizedReviewerVerdict(actors=("alice",), approved=True, ambiguous_actor=True)]
        )
        is False
    )

    # Truncated / incomplete evidence fails closed even with valid actor
    assert (
        evaluate_pr_approval(
            [NormalizedReviewerVerdict(actors=("alice",), approved=True)],
            evidence_complete=False,
        )
        is False
    )

    # Bot detection via provider flag, bot_accounts, and bot_identities (bare + [bot])
    bot_verdict = NormalizedReviewerVerdict(actors=("ci-helper",), approved=True, is_bot=True)
    assert evaluate_pr_approval([bot_verdict]) is False
    assert (
        evaluate_pr_approval(
            [bot_verdict],
            policy=ApprovalPolicyConfig(ignore_bot_approvers=False),
        )
        is True
    )
    # ignore_bot_approvers=False still enforces authorized_approvers when non-empty
    assert (
        evaluate_pr_approval(
            [bot_verdict],
            policy=ApprovalPolicyConfig(ignore_bot_approvers=False, authorized_approvers=["alice"]),
        )
        is False
    )
    assert (
        evaluate_pr_approval(
            [bot_verdict],
            policy=ApprovalPolicyConfig(
                ignore_bot_approvers=False, authorized_approvers=["ci-helper"]
            ),
        )
        is True
    )

    # Configured bot_identities match bare slug <-> [bot] across ALL canonical identifiers
    assert (
        evaluate_pr_approval(
            [NormalizedReviewerVerdict(actors=("alt-id", "forgecruise-bot"), approved=True)],
            bot_identities=("forgecruise-bot[bot]",),
        )
        is False
    )
    assert (
        evaluate_pr_approval(
            [NormalizedReviewerVerdict(actors=("forgecruise-bot[bot]",), approved=True)],
            bot_identities=("forgecruise-bot",),
        )
        is False
    )
    assert (
        evaluate_pr_approval(
            [NormalizedReviewerVerdict(actors=("svc-reviewer",), approved=True)],
            policy=ApprovalPolicyConfig(bot_accounts=["SVC-REVIEWER[bot]"]),
        )
        is False
    )

    # authorized_approvers matches case-insensitively across canonical IDs
    policy_restricted = ApprovalPolicyConfig(authorized_approvers=["Lead-One"])
    assert (
        evaluate_pr_approval(
            [NormalizedReviewerVerdict(actors=("lead-one",), approved=True)],
            policy=policy_restricted,
        )
        is True
    )
    assert (
        evaluate_pr_approval(
            [NormalizedReviewerVerdict(actors=("other-dev",), approved=True)],
            policy=policy_restricted,
        )
        is False
    )

    # Unconditional blocking veto regardless of authorized_approvers or ignore_bot_approvers
    for ignore_bots in (True, False):
        assert (
            evaluate_pr_approval(
                [
                    NormalizedReviewerVerdict(actors=("lead-one",), approved=True),
                    NormalizedReviewerVerdict(
                        actors=("some-bot",),
                        approved=False,
                        blocking_veto=True,
                        is_bot=True,
                    ),
                ],
                policy=ApprovalPolicyConfig(
                    authorized_approvers=["lead-one"],
                    ignore_bot_approvers=ignore_bots,
                ),
            )
            is False
        )
        # Even anonymous blocking veto blocks
        assert (
            evaluate_pr_approval(
                [
                    NormalizedReviewerVerdict(actors=("lead-one",), approved=True),
                    NormalizedReviewerVerdict(actors=(), blocking_veto=True),
                ],
                policy=ApprovalPolicyConfig(
                    authorized_approvers=["lead-one"],
                    ignore_bot_approvers=ignore_bots,
                ),
            )
            is False
        )


# ---------------------------------------------------------------------------
# 3. Adapter-level ApprovalPolicyConfig enforcement (all 4 providers)
# ---------------------------------------------------------------------------


def test_bitbucket_server_approval_policy_and_native_vetoes() -> None:
    head_sha = "1111aaaa2222bbbb"
    alice_pr = {
        "fromRef": {"displayId": "fc/FEAT-062", "latestCommit": head_sha},
        "reviewers": [
            {
                "user": {
                    "name": "alice.smith",
                    "slug": "alice_slug",
                    "displayName": "Alice Display",
                    "type": "NORMAL",
                },
                "approved": True,
                "status": "APPROVED",
                "lastReviewedCommit": head_sha,
            }
        ],
        "participants": [],
    }
    # Matches user.name and user.slug (case-insensitive), NEVER displayName
    assert (
        _is_server_pr_approved(
            alice_pr, approval_policy=ApprovalPolicyConfig(authorized_approvers=["ALICE.SMITH"])
        )
        is True
    )
    assert (
        _is_server_pr_approved(
            alice_pr, approval_policy=ApprovalPolicyConfig(authorized_approvers=["alice_slug"])
        )
        is True
    )
    assert (
        _is_server_pr_approved(
            alice_pr, approval_policy=ApprovalPolicyConfig(authorized_approvers=["Alice Display"])
        )
        is False
    )

    # Display-name-only / missing user fails closed
    assert (
        _is_server_pr_approved(
            {
                "fromRef": {"latestCommit": head_sha},
                "reviewers": [
                    {
                        "user": {"displayName": "Alice Display"},
                        "approved": True,
                        "lastReviewedCommit": head_sha,
                    }
                ],
            }
        )
        is False
    )
    assert (
        _is_server_pr_approved(
            {
                "fromRef": {"latestCommit": head_sha},
                "reviewers": [{"approved": True, "lastReviewedCommit": head_sha}],
            }
        )
        is False
    )

    # SERVICE account excluded by default; allowed when ignore_bot_approvers=False
    service_pr = {
        "fromRef": {"displayId": "fc/FEAT-062", "latestCommit": head_sha},
        "reviewers": [
            {
                "user": {"name": "svc-ci", "slug": "svc-ci", "type": "SERVICE"},
                "approved": True,
                "status": "APPROVED",
                "lastReviewedCommit": head_sha,
            }
        ],
    }
    assert _is_server_pr_approved(service_pr) is False
    assert (
        _is_server_pr_approved(
            service_pr, approval_policy=ApprovalPolicyConfig(ignore_bot_approvers=False)
        )
        is True
    )
    assert (
        _is_server_pr_approved(
            service_pr,
            approval_policy=ApprovalPolicyConfig(
                ignore_bot_approvers=False, authorized_approvers=["alice.smith"]
            ),
        )
        is False
    )

    # Configured host_auth.bot_name / bot_accounts excluded via slug or name
    assert _is_server_pr_approved(alice_pr, bot_identities=("alice_slug",)) is False
    assert (
        _is_server_pr_approved(
            alice_pr, approval_policy=ApprovalPolicyConfig(bot_accounts=["alice.smith"])
        )
        is False
    )

    # NEEDS_WORK veto in EITHER reviewers OR participants blocks unconditionally
    veto_in_reviewers = {
        "fromRef": {"displayId": "fc/FEAT-062", "latestCommit": head_sha},
        "reviewers": [
            *alice_pr["reviewers"],
            {"user": {"name": "bob", "type": "SERVICE"}, "approved": False, "status": "NEEDS_WORK"},
        ],
        "participants": [],
    }
    veto_in_participants = {
        "fromRef": {"displayId": "fc/FEAT-062", "latestCommit": head_sha},
        "reviewers": list(alice_pr["reviewers"]),
        "participants": [
            {"user": {"name": "carol", "type": "NORMAL"}, "approved": False, "status": "NEEDS_WORK"}
        ],
    }
    strict_policy = ApprovalPolicyConfig(
        authorized_approvers=["alice.smith"], ignore_bot_approvers=True
    )
    assert _is_server_pr_approved(veto_in_reviewers, approval_policy=strict_policy) is False
    assert _is_server_pr_approved(veto_in_participants, approval_policy=strict_policy) is False


def test_bitbucket_cloud_approval_policy_and_native_vetoes() -> None:
    cloud_pr = {
        "participants": [
            {
                "approved": True,
                "state": "approved",
                "user": {
                    "uuid": "{1111-2222}",
                    "account_id": "557058:abcdef",
                    "nickname": "alice-nick",
                    "display_name": "Alice Display",
                    "type": "user",
                },
            }
        ]
    }
    # Only immutable identifiers may authorize approvals.
    for allowed in ("{1111-2222}", "557058:ABCDEF"):
        assert (
            _is_cloud_pr_approved(
                cloud_pr, approval_policy=ApprovalPolicyConfig(authorized_approvers=[allowed])
            )
            is True
        )
    assert (
        _is_cloud_pr_approved(
            cloud_pr, approval_policy=ApprovalPolicyConfig(authorized_approvers=["Alice Display"])
        )
        is False
    )

    assert not _is_cloud_pr_approved(
        cloud_pr, approval_policy=ApprovalPolicyConfig(authorized_approvers=["alice-nick"])
    )
    for user in ({"nickname": "alice-nick"}, {"uuid": "{other}", "nickname": "557058:abcdef"}):
        assert not _is_cloud_pr_approved(
            {"participants": [{"approved": True, "user": user}]},
            approval_policy=ApprovalPolicyConfig(
                authorized_approvers=["alice-nick", "557058:abcdef"]
            ),
        )

    # Display-name-only / missing user fails closed
    assert (
        _is_cloud_pr_approved(
            {
                "participants": [
                    {
                        "approved": True,
                        "state": "approved",
                        "user": {"display_name": "Alice Display"},
                    }
                ]
            }
        )
        is False
    )
    assert (
        _is_cloud_pr_approved({"participants": [{"approved": True, "state": "approved"}]}) is False
    )

    # Bot exclusion via bot_accounts / host_auth.bot_name / user.type == "bot"
    assert _is_cloud_pr_approved(cloud_pr, bot_identities=("alice-nick",)) is False
    assert (
        _is_cloud_pr_approved(
            cloud_pr, approval_policy=ApprovalPolicyConfig(bot_accounts=["{1111-2222}"])
        )
        is False
    )
    bot_cloud_pr = {
        "participants": [
            {
                "approved": True,
                "state": "approved",
                "user": {"uuid": "{bot-1}", "nickname": "ci-bot", "type": "bot"},
            }
        ]
    }
    assert _is_cloud_pr_approved(bot_cloud_pr) is False
    assert (
        _is_cloud_pr_approved(
            bot_cloud_pr, approval_policy=ApprovalPolicyConfig(ignore_bot_approvers=False)
        )
        is True
    )

    app_pr = {
        "participants": [{"approved": True, "user": {"account_id": "app1", "type": "app_user"}}]
    }
    assert not _is_cloud_pr_approved(app_pr)
    assert not _is_cloud_pr_approved(
        app_pr, approval_policy=ApprovalPolicyConfig(authorized_approvers=["app1"])
    )
    assert _is_cloud_pr_approved(
        app_pr, approval_policy=ApprovalPolicyConfig(ignore_bot_approvers=False)
    )

    # changes_requested blocks unconditionally
    vetoed = {
        "participants": [
            *cloud_pr["participants"],
            {
                "approved": False,
                "state": "changes_requested",
                "user": {"uuid": "{bob}", "nickname": "bob"},
            },
        ]
    }
    assert (
        _is_cloud_pr_approved(
            vetoed, approval_policy=ApprovalPolicyConfig(authorized_approvers=["{1111-2222}"])
        )
        is False
    )


def test_github_approval_policy_bot_types_truncation_and_native_gates(tmp_path: Path) -> None:
    # GraphQL open-PR query retrieves author { __typename login } and pageInfo { hasNextPage }
    assert "pageInfo" in _OPEN_PRS_GRAPHQL_QUERY
    assert "hasNextPage" in _OPEN_PRS_GRAPHQL_QUERY
    assert "__typename" in _OPEN_PRS_GRAPHQL_QUERY
    assert "login" in _OPEN_PRS_GRAPHQL_QUERY

    base: dict[str, Any] = {
        "number": 77,
        "url": "https://github.com/org/repo/pull/77",
        "headRefName": "fc/FEAT-062",
        "baseRefName": "main",
        "headRefOid": "abcd1234",
        "state": "OPEN",
        "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [],
    }

    # 1. Aggregate APPROVED alone (empty or missing latestReviews) NEVER bypasses actor checks
    assert _parse_gh_pr_payload({**base, "reviewDecision": "APPROVED"}).approved is False
    assert (
        _parse_gh_pr_payload({**base, "reviewDecision": "APPROVED", "latestReviews": []}).approved
        is False
    )

    # 2. Canonical author.login matched (never display name)
    alice_payload = {
        **base,
        "reviewDecision": "APPROVED",
        "latestReviews": [
            {
                "state": "APPROVED",
                "commit": {"oid": "abcd1234"},
                "author": {"login": "alice", "name": "Alice Display", "__typename": "User"},
            }
        ],
    }
    assert (
        _parse_gh_pr_payload(
            alice_payload,
            approval_policy=ApprovalPolicyConfig(authorized_approvers=["ALICE"]),
        ).approved
        is True
    )
    assert (
        _parse_gh_pr_payload(
            alice_payload,
            approval_policy=ApprovalPolicyConfig(authorized_approvers=["Alice Display"]),
        ).approved
        is False
    )

    # 3. Bot detection: __typename=Bot, type=Bot, [bot], app/, github_app.bot_name (bare & [bot])
    bot_payloads = [
        {
            **base,
            "reviewDecision": "APPROVED",
            "latestReviews": [
                {
                    "state": "APPROVED",
                    "commit": {"oid": "abcd1234"},
                    "author": {"login": "dependabot", "__typename": "Bot"},
                }
            ],
        },
        {
            **base,
            "reviewDecision": "APPROVED",
            "latestReviews": [
                {
                    "state": "APPROVED",
                    "commit": {"oid": "abcd1234"},
                    "author": {"login": "ci-bot[bot]", "type": "Bot"},
                }
            ],
        },
        {
            **base,
            "reviewDecision": "APPROVED",
            "latestReviews": [
                {
                    "state": "APPROVED",
                    "commit": {"oid": "abcd1234"},
                    "author": {"login": "app/release-bot"},
                }
            ],
        },
    ]
    for bot_p in bot_payloads:
        assert _parse_gh_pr_payload(bot_p).approved is False
        assert (
            _parse_gh_pr_payload(
                bot_p, approval_policy=ApprovalPolicyConfig(ignore_bot_approvers=False)
            ).approved
            is True
        )

    # GitHub App bot_name matches both bare slug and <slug>[bot]
    bare_app_bot = {
        **base,
        "reviewDecision": "APPROVED",
        "latestReviews": [
            {
                "state": "APPROVED",
                "commit": {"oid": "abcd1234"},
                "author": {"login": "forgecruise-bot"},
            }
        ],
    }
    assert (
        _parse_gh_pr_payload(bare_app_bot, bot_identities=("forgecruise-bot[bot]",)).approved
        is False
    )

    # 4. Truncated / incomplete review evidence fails closed (GraphQL pageInfo, totalCount, 100-cap)
    truncated_graphql = {
        **base,
        "reviewDecision": "APPROVED",
        "latestReviews": {
            "pageInfo": {"hasNextPage": True},
            "nodes": [
                {"state": "APPROVED", "author": {"login": "alice", "__typename": "User"}},
            ],
        },
    }
    assert _parse_gh_pr_payload(truncated_graphql).approved is False

    truncated_count = {
        **base,
        "reviewDecision": "APPROVED",
        "latestReviews": {
            "pageInfo": {"hasNextPage": False},
            "totalCount": 2,
            "nodes": [
                {"state": "APPROVED", "author": {"login": "alice", "__typename": "User"}},
            ],
        },
    }
    assert _parse_gh_pr_payload(truncated_count).approved is False

    capped_100 = {
        **base,
        "reviewDecision": "APPROVED",
        "latestReviews": [
            {"state": "APPROVED", "author": {"login": f"user-{i}", "__typename": "User"}}
            for i in range(100)
        ],
    }
    assert _parse_gh_pr_payload(capped_100).approved is False

    # 5. Native gates preserved unconditionally
    for bad_decision in ("REVIEW_REQUIRED", "CHANGES_REQUESTED", "CUSTOM_UNKNOWN"):
        assert (
            _parse_gh_pr_payload(
                {**alice_payload, "reviewDecision": bad_decision},
                approval_policy=ApprovalPolicyConfig(
                    authorized_approvers=["alice"], ignore_bot_approvers=False
                ),
            ).approved
            is False
        )
    vetoed_payload = {
        **base,
        "reviewDecision": "APPROVED",
        "latestReviews": [
            {"state": "APPROVED", "author": {"login": "alice", "__typename": "User"}},
            {"state": "CHANGES_REQUESTED", "author": {"login": "bot-x", "__typename": "Bot"}},
        ],
    }
    assert (
        _parse_gh_pr_payload(
            vetoed_payload,
            approval_policy=ApprovalPolicyConfig(authorized_approvers=["alice"]),
        ).approved
        is False
    )

    # 6. End-to-end GitHubCLIAdapter with token_provider + GraphQL pagination truncation fail-closed
    fake_pem = tmp_path / "bot.pem"
    fake_pem.write_text("DUMMY", encoding="utf-8")
    provider = GitHubAppTokenProvider(
        GitHubAppConfig(
            app_id=10,
            installation_id=20,
            private_key_path=str(fake_pem),
            bot_name="forgecruise-bot[bot]",
        ),
        sign_fn=lambda _d, _p: b"sig",
        http_post_fn=lambda _u, _h: {"token": "ghs_tok"},
    )

    def fake_gh(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if argv[1:3] == ["pr", "view"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(bare_app_bot), "")
        if argv[1:3] == ["pr", "list"]:
            # Return 100 entries to trigger GraphQL path
            return subprocess.CompletedProcess(
                argv,
                0,
                json.dumps([{**base, "number": i} for i in range(1, 101)]),
                "",
            )
        if argv[1:3] == ["api", "graphql"]:
            query_arg = next((arg for arg in argv if arg.startswith("query=")), "")
            if "pullRequest(number:" in query_arg:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    json.dumps(
                        {
                            "data": {
                                "repository": {
                                    "pullRequest": {
                                        "number": 77,
                                        "url": "https://github.com/org/repo/pull/77",
                                        "headRefName": "fc/FEAT-062",
                                        "baseRefName": "main",
                                        "headRefOid": "abcd1234",
                                        "state": "OPEN",
                                        "reviewDecision": "APPROVED",
                                        "mergeStateStatus": "CLEAN",
                                        "latestReviews": {
                                            "pageInfo": {"hasNextPage": False},
                                            "nodes": [
                                                {
                                                    "state": "APPROVED",
                                                    "author": {
                                                        "__typename": "Bot",
                                                        "login": "forgecruise-bot",
                                                    },
                                                }
                                            ],
                                        },
                                        "commits": {"nodes": []},
                                    }
                                }
                            }
                        }
                    ),
                    "",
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
                                    "nodes": [
                                        {
                                            "number": 10,
                                            "url": "https://github.com/org/repo/pull/10",
                                            "headRefName": "fc/FEAT-062",
                                            "baseRefName": "main",
                                            "headRefOid": "1" * 40,
                                            "state": "OPEN",
                                            "reviewDecision": "APPROVED",
                                            "mergeStateStatus": "CLEAN",
                                            "latestReviews": {
                                                "pageInfo": {"hasNextPage": True},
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
                ),
                "",
            )
        raise AssertionError(f"Unexpected gh command: {argv}")

    adapter = GitHubCLIAdapter(
        tmp_path,
        token_provider=provider,
        runner_fn=fake_gh,
        approval_policy=ApprovalPolicyConfig(authorized_approvers=[]),
    )
    pr_view = adapter.get_pull_request(branch_name="fc/FEAT-062")
    assert pr_view is not None and pr_view.approved is False
    open_prs = adapter.list_open_pull_requests("fc/")
    assert len(open_prs) == 1 and open_prs[0].approved is False


def test_github_hydrates_untyped_gh_reviews_for_get_and_small_list(tmp_path: Path) -> None:
    assert "pageInfo" in _PR_BY_NUMBER_GRAPHQL_QUERY
    assert "hasNextPage" in _PR_BY_NUMBER_GRAPHQL_QUERY
    assert "__typename" in _PR_BY_NUMBER_GRAPHQL_QUERY

    base: dict[str, Any] = {
        "number": 88,
        "url": "https://github.com/org/repo/pull/88",
        "headRefName": "fc/FEAT-062",
        "baseRefName": "main",
        "headRefOid": "abcd1234",
        "state": "OPEN",
        "reviewDecision": "APPROVED",
        "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [],
    }

    # 1. Direct _parse_gh_pr_payload fails closed when author lacks type under ignore_bot_approvers
    untyped_bot_payload = {
        **base,
        "latestReviews": [
            {
                "state": "APPROVED",
                "commit": {"oid": "abcd1234"},
                "author": {"login": "dependabot"},
            }
        ],
    }
    assert _parse_gh_pr_payload(untyped_bot_payload).approved is False
    assert (
        _parse_gh_pr_payload(
            untyped_bot_payload,
            approval_policy=ApprovalPolicyConfig(ignore_bot_approvers=False),
        ).approved
        is True
    )

    # 2. get_pull_request() hydrates untyped gh pr view via GraphQL for Bot, User, and pagination
    graphql_reviews_state: dict[str, Any] = {
        "hasNextPage": False,
        "nodes": [
            {
                "state": "APPROVED",
                "commit": {"oid": "abcd1234"},
                "author": {"__typename": "Bot", "login": "dependabot"},
            }
        ],
    }
    recorded_cmds: list[list[str]] = []

    def fake_gh_view_and_list(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(argv))
        if argv[1:3] == ["pr", "view"]:
            # Real `gh pr view --json latestReviews` omits __typename, type, and pageInfo
            return subprocess.CompletedProcess(argv, 0, json.dumps(untyped_bot_payload), "")
        if argv[1:3] == ["pr", "list"]:
            # Fewer than 100 open PRs, with untyped latestReviews from `gh pr list`
            return subprocess.CompletedProcess(argv, 0, json.dumps([untyped_bot_payload]), "")
        if argv[1:3] == ["api", "graphql"]:
            query_arg = next((arg for arg in argv if arg.startswith("query=")), "")
            assert "latestReviews: latestOpinionatedReviews(first: 100)" in query_arg
            pr_node = {
                "number": 88,
                "url": "https://github.com/org/repo/pull/88",
                "headRefName": "fc/FEAT-062",
                "baseRefName": "main",
                "headRefOid": "abcd1234",
                "state": "OPEN",
                "reviewDecision": untyped_bot_payload["reviewDecision"],
                "mergeStateStatus": "CLEAN",
                "latestReviews": {
                    "pageInfo": {"hasNextPage": graphql_reviews_state["hasNextPage"]},
                    "nodes": list(graphql_reviews_state["nodes"]),
                },
                "commits": {"nodes": []},
            }
            if "pullRequest(number:" in query_arg:
                assert "number=88" in argv
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    json.dumps({"data": {"repository": {"pullRequest": pr_node}}}),
                    "",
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
                                    "nodes": [pr_node],
                                }
                            }
                        }
                    }
                ),
                "",
            )
        raise AssertionError(f"Unexpected gh command: {argv}")

    adapter_default = GitHubCLIAdapter(tmp_path, runner_fn=fake_gh_view_and_list)

    # 2a. GitHub App Bot (bare slug "dependabot") rejected on BOTH get_pull_request and <100 list
    pr_bot = adapter_default.get_pull_request(branch_name="fc/FEAT-062")
    assert pr_bot is not None and pr_bot.approved is False
    assert any(cmd[1:3] == ["api", "graphql"] for cmd in recorded_cmds)

    recorded_cmds.clear()
    listed_bot = adapter_default.list_open_pull_requests("fc/")
    assert len(listed_bot) == 1 and listed_bot[0].approved is False
    assert any(cmd[1:3] == ["api", "graphql"] for cmd in recorded_cmds)

    # 2b. Explicit ignore_bot_approvers=False allows Bot and matches canonical <slug>[bot]
    adapter_allow_bot = GitHubCLIAdapter(
        tmp_path,
        runner_fn=fake_gh_view_and_list,
        approval_policy=ApprovalPolicyConfig(
            ignore_bot_approvers=False, authorized_approvers=["dependabot[bot]"]
        ),
    )
    pr_bot_allowed = adapter_allow_bot.get_pull_request(branch_name="fc/FEAT-062")
    assert pr_bot_allowed is not None and pr_bot_allowed.approved is True

    # 2c. Human User (__typename="User") approved when pageInfo.hasNextPage=False
    graphql_reviews_state["nodes"] = [
        {
            "state": "APPROVED",
            "commit": {"oid": "abcd1234"},
            "author": {"__typename": "User", "login": "alice"},
        }
    ]
    graphql_reviews_state["hasNextPage"] = False
    pr_human = adapter_default.get_pull_request(branch_name="fc/FEAT-062")
    assert pr_human is not None and pr_human.approved is True
    listed_human = adapter_default.list_open_pull_requests("fc/")
    assert len(listed_human) == 1 and listed_human[0].approved is True

    # 2d. Truncated GraphQL latestReviews (hasNextPage=True) fails closed on both paths
    graphql_reviews_state["hasNextPage"] = True
    pr_trunc = adapter_default.get_pull_request(branch_name="fc/FEAT-062")
    assert pr_trunc is not None and pr_trunc.approved is False
    listed_trunc = adapter_default.list_open_pull_requests("fc/")
    assert len(listed_trunc) == 1 and listed_trunc[0].approved is False

    # A comment cannot replace a reviewer's last approval or veto on either CLI path.
    alice = {"login": "alice", "__typename": "User"}
    bob = {"login": "bob", "__typename": "User"}
    approval = {"state": "APPROVED", "commit": {"oid": "abcd1234"}, "author": alice}
    graphql_reviews_state["hasNextPage"] = False
    for veto in (False, True):
        comment = {"state": "COMMENTED", "author": bob if veto else alice}
        untyped_bot_payload["reviewDecision"] = "" if veto else "APPROVED"
        untyped_bot_payload["latestReviews"] = [approval, comment] if veto else [comment]
        graphql_reviews_state["nodes"] = [approval]
        if veto:
            graphql_reviews_state["nodes"].append({"state": "CHANGES_REQUESTED", "author": bob})
        recorded_cmds.clear()
        pr = adapter_default.get_pull_request(branch_name="fc/FEAT-062")
        assert pr is not None and pr.approved is (not veto)
        listed = adapter_default.list_open_pull_requests("fc/")
        assert len(listed) == 1 and listed[0].approved is (not veto)
        assert sum(cmd[1:3] == ["api", "graphql"] for cmd in recorded_cmds) == 2


def test_gitlab_approval_policy_bots_and_native_gates() -> None:
    approvals_alice = {
        "approved": True,
        "approvals_left": 0,
        "approved_by": [{"user": {"username": "alice_gl", "name": "Alice Display", "bot": False}}],
    }
    # Matches canonical username, NEVER display name
    assert (
        _is_gitlab_mr_approved(
            approvals_alice,
            approval_policy=ApprovalPolicyConfig(authorized_approvers=["ALICE_GL"]),
        )
        is True
    )
    assert (
        _is_gitlab_mr_approved(
            approvals_alice,
            approval_policy=ApprovalPolicyConfig(authorized_approvers=["Alice Display"]),
        )
        is False
    )

    # Display-name-only / empty actor fails closed
    assert (
        _is_gitlab_mr_approved(
            {"approved": True, "approvals_left": 0, "approved_by": [{"user": {"name": "Alice"}}]}
        )
        is False
    )

    # Native gates preserved BEFORE actor eligibility
    assert (
        _is_gitlab_mr_approved(
            {**approvals_alice, "approved": False},
            approval_policy=ApprovalPolicyConfig(authorized_approvers=["alice_gl"]),
        )
        is False
    )
    assert (
        _is_gitlab_mr_approved(
            {**approvals_alice, "approvals_left": 1},
            approval_policy=ApprovalPolicyConfig(authorized_approvers=["alice_gl"]),
        )
        is False
    )
    assert (
        _is_gitlab_mr_approved(
            {**approvals_alice, "changes_requested": True},
            approval_policy=ApprovalPolicyConfig(authorized_approvers=["alice_gl"]),
        )
        is False
    )
    assert (
        _is_gitlab_mr_approved(
            approvals_alice,
            {"detailed_merge_status": "requested_changes"},
            approval_policy=ApprovalPolicyConfig(authorized_approvers=["alice_gl"]),
        )
        is False
    )
    assert (
        _is_gitlab_mr_approved(
            approvals_alice,
            {"reviewers": [{"username": "bob", "state": "requested_changes"}]},
            approval_policy=ApprovalPolicyConfig(authorized_approvers=["alice_gl"]),
        )
        is False
    )

    # user.bot flag and bot_identities / bot_accounts exclusion
    bot_approvals = {
        "approved": True,
        "approvals_left": 0,
        "approved_by": [{"user": {"username": "project_1_bot", "bot": True}}],
    }
    assert _is_gitlab_mr_approved(bot_approvals) is False
    assert (
        _is_gitlab_mr_approved(
            bot_approvals,
            approval_policy=ApprovalPolicyConfig(ignore_bot_approvers=False),
        )
        is True
    )
    assert _is_gitlab_mr_approved(approvals_alice, bot_identities=("alice_gl[bot]",)) is False


def test_factory_build_host_wires_approval_policy_and_bot_identities(
    tmp_path: Path, runtime_store: RuntimeStore
) -> None:
    policy = ApprovalPolicyConfig(
        authorized_approvers=["lead-eng"],
        ignore_bot_approvers=True,
        bot_accounts=["release-bot"],
    )

    def _ctx(host: HostKind, **extra: Any) -> WorkspaceContext:
        return WorkspaceContext(
            mode=WorkspaceMode.SINGLE_REPO,
            workspace_root=tmp_path,
            control_root=tmp_path,
            config=ProjectConfig(host=host, approval_policy=policy, **extra),
            specs_root=tmp_path / "specs",
            lessons_dir=tmp_path / "specs" / "lessons",
            state_dir=tmp_path / "state",
            runtime_db=runtime_store.db_path,
            worktrees_dir=tmp_path / "worktrees",
            target_repo=tmp_path,
        )

    gh = build_host(
        _ctx(
            HostKind.GITHUB,
            github_app=GitHubAppConfig(app_id=1, installation_id=2, bot_name="fc-gh-bot[bot]"),
        ),
        runtime_store,
    )
    assert isinstance(gh, GitHubCLIAdapter)
    assert gh.approval_policy == policy
    assert "fc-gh-bot[bot]" in gh._effective_bot_identities()

    gl = build_host(
        _ctx(
            HostKind.GITLAB,
            host_auth=HostAuthConfig(provider="gitlab", bot_name="fc-gl-bot"),
        ),
        runtime_store,
    )
    assert isinstance(gl, GitLabAdapter)
    assert gl.approval_policy == policy
    assert "fc-gl-bot" in gl._effective_bot_identities()

    bb = build_host(
        _ctx(
            HostKind.BITBUCKET,
            host_auth=HostAuthConfig(
                provider="bitbucket",
                flavor="server",
                api_base_url="https://bb.example.test",
                project_key="ENG",
                repo_slug="core",
                bot_name="fc-bb-bot",
            ),
        ),
        runtime_store,
    )
    assert isinstance(bb, BitbucketAdapter)
    assert bb.approval_policy == policy
    assert bb.delegate.approval_policy == policy
    assert "fc-bb-bot" in bb.delegate._effective_bot_identities()


# ---------------------------------------------------------------------------
# 4. Bitbucket Server reviewer reconciliation & scrubbed SSH diagnostics
# ---------------------------------------------------------------------------


def test_bitbucket_server_reviewer_reconciliation_and_no_approval_restoration(
    tmp_path: Path,
) -> None:
    host_auth = HostAuthConfig(
        provider="bitbucket",
        flavor="server",
        api_base_url="https://bitbucket.example.test",
        project_key="ENG",
        repo_slug="core",
        token_env="BB_BOT",
    )

    state: dict[str, Any] = {
        "exists": False,
        "version": 0,
        "head_sha": "aaa1111",
        "reviewers": [],
        "fail_create_409_once": False,
        "fail_put_409_once": False,
    }
    recorded_posts: list[dict[str, Any]] = []
    recorded_puts: list[dict[str, Any]] = []

    def _pr_body() -> dict[str, Any]:
        return {
            "id": 50,
            "version": state["version"],
            "title": "FEAT-062: Bitbucket squash-ff-only and approval policy",
            "state": "OPEN",
            "fromRef": {
                "id": "refs/heads/fc/FEAT-062",
                "displayId": "fc/FEAT-062",
                "latestCommit": state["head_sha"],
            },
            "toRef": {"id": "refs/heads/main", "displayId": "main"},
            "reviewers": list(state["reviewers"]),
        }

    def fake_http(
        method: str, url: str, _headers: dict[str, str], body: bytes | None, _timeout: int
    ) -> HttpResponse:
        parsed = json.loads(body.decode("utf-8")) if body else None
        if "/pull-requests?" in url and method == "GET":
            return _json_resp(
                {"values": [_pr_body()] if state["exists"] else [], "isLastPage": True}
            )
        if url.endswith("/pull-requests") and method == "POST":
            assert isinstance(parsed, dict)
            recorded_posts.append(parsed)
            if state["fail_create_409_once"]:
                state["fail_create_409_once"] = False
                state["exists"] = True
                state["version"] = 1
                state["reviewers"] = [
                    {
                        "user": {"name": "server-added", "slug": "server-added"},
                        "approved": False,
                        "status": "UNAPPROVED",
                    }
                ]
                return _json_resp({"errors": [{"message": "Already exists"}]}, status=409)
            state["exists"] = True
            state["version"] = 1
            state["reviewers"] = [
                {
                    "user": {"name": r["user"]["name"], "slug": f"{r['user']['name']}_slug"},
                    "approved": False,
                    "status": "UNAPPROVED",
                }
                for r in parsed.get("reviewers", [])
            ]
            return _json_resp(_pr_body(), status=201)
        if url.endswith("/pull-requests/50") and method == "GET":
            return _json_resp(_pr_body())
        if url.endswith("/pull-requests/50") and method == "PUT":
            assert isinstance(parsed, dict)
            recorded_puts.append(parsed)
            # PUT payload must NEVER contain approval verdict fields
            for rev in parsed.get("reviewers", []):
                assert "approved" not in rev
                assert "status" not in rev
            if state["fail_put_409_once"]:
                state["fail_put_409_once"] = False
                state["version"] += 1
                # Concurrent server-side reviewer addition
                state["reviewers"].append(
                    {
                        "user": {"name": "carol", "slug": "carol_slug"},
                        "approved": False,
                        "status": "UNAPPROVED",
                    }
                )
                return _json_resp({"errors": [{"message": "Outdated version"}]}, status=409)
            state["version"] += 1
            # Server preserves existing reviewers and adds any new ones; if head changed,
            # server resets approvals to UNAPPROVED (never restored by PUT).
            by_name = {r["user"]["name"].lower(): r for r in state["reviewers"]}
            new_list: list[dict[str, Any]] = []
            for r in parsed.get("reviewers", []):
                uname = r["user"]["name"]
                if uname.lower() in by_name:
                    new_list.append(by_name[uname.lower()])
                else:
                    new_list.append(
                        {
                            "user": {"name": uname, "slug": f"{uname}_slug"},
                            "approved": False,
                            "status": "UNAPPROVED",
                        }
                    )
            state["reviewers"] = new_list
            return _json_resp(_pr_body())
        if url.endswith("/pull-requests/50/merge") and method == "GET":
            return _json_resp({"conflicted": False, "outcome": "CLEAN"})
        if "/rest/build-status/1.0/commits/" in url and method == "GET":
            return _json_resp({"values": []})
        raise AssertionError(f"Unexpected HTTP call: {method} {url}")

    adapter = BitbucketServerAdapter(
        tmp_path,
        host_auth=host_auth,
        push_branch=False,
        http_fn=fake_http,
        env={"BB_BOT": "BBDC-token-123"},
    )

    # 1. Create PR threads deduplicated, stripped spec.reviewers
    spec = _sample_spec(reviewers=[" alice ", "ALICE", "bob"])
    pr = adapter.ensure_pull_request(
        spec=spec,
        branch_name="fc/FEAT-062",
        target_branch="main",
        head_sha="aaa1111",
        body="initial",
    )
    assert pr.number == 50
    assert recorded_posts[-1]["reviewers"] == [
        {"user": {"name": "alice"}},
        {"user": {"name": "bob"}},
    ]

    # 2. Unchanged update matches by user.slug without duplicating; does not send verdict fields
    state["reviewers"][0]["approved"] = True
    state["reviewers"][0]["status"] = "APPROVED"
    state["reviewers"][0]["lastReviewedCommit"] = "aaa1111"
    spec_by_slug = _sample_spec(reviewers=["alice_slug", "bob"])
    pr2 = adapter.ensure_pull_request(
        spec=spec_by_slug,
        branch_name="fc/FEAT-062",
        target_branch="main",
        head_sha="aaa1111",
        body="unchanged reviewers",
    )
    assert recorded_puts[-1]["reviewers"] == [
        {"user": {"name": "alice"}},
        {"user": {"name": "bob"}},
    ]
    assert pr2.approved is True

    # 3. Concurrent server-side reviewer addition + 409 retry unions desired & server reviewers
    state["fail_put_409_once"] = True
    spec_plus_dave = _sample_spec(reviewers=["alice", "dave"])
    adapter.ensure_pull_request(
        spec=spec_plus_dave,
        branch_name="fc/FEAT-062",
        target_branch="main",
        head_sha="aaa1111",
        body="with dave",
    )
    assert [r["user"]["name"] for r in recorded_puts[-1]["reviewers"]] == [
        "alice",
        "bob",
        "carol",
        "dave",
    ]

    # 4. Head-changed approval reset: server resets approvals; PUT never restores them
    state["head_sha"] = "bbb2222"
    for r in state["reviewers"]:
        r["approved"] = False
        r["status"] = "UNAPPROVED"
    pr_reset = adapter.ensure_pull_request(
        spec=spec_plus_dave,
        branch_name="fc/FEAT-062",
        target_branch="main",
        head_sha="bbb2222",
        body="after autofix push",
    )
    assert pr_reset.approved is False

    # 5. 409 create-race reconciles spec.reviewers with raced PR
    state["exists"] = False
    state["fail_create_409_once"] = True
    recorded_puts.clear()
    adapter.ensure_pull_request(
        spec=_sample_spec(reviewers=["alice", "bob"]),
        branch_name="fc/FEAT-062",
        target_branch="main",
        head_sha="bbb2222",
        body="create race",
    )
    assert len(recorded_puts) == 1
    assert [r["user"]["name"] for r in recorded_puts[0]["reviewers"]] == [
        "server-added",
        "alice",
        "bob",
    ]


def test_bitbucket_server_ssh_remote_http_failure_scrubbed_hint_and_base_url_precedence(
    tmp_path: Path,
) -> None:
    bot_secret = "BBDC-secret-token-999"
    ssh_remote_with_creds = "ssh://git:superSecretSshPass@bitbucket.corp.internal:7999/ENG/app.git"

    # 1. ssh:// remote without host_auth.api_base_url appends scrubbed actionable hint on HTTP fail
    adapter_no_base = BitbucketServerAdapter(
        tmp_path,
        host_auth=HostAuthConfig(provider="bitbucket", flavor="server", token_env="BB_BOT"),
        repo_url=ssh_remote_with_creds,
        http_fn=lambda *_a: HttpResponse(
            status=404,
            body=f"Not found for {ssh_remote_with_creds} token={bot_secret}".encode(),
        ),
        env={"BB_BOT": bot_secret},
    )
    with pytest.raises(GitHostError) as exc_http:
        adapter_no_base.post_comment(pr_number=5, body="hi")
    msg_http = str(exc_http.value)
    assert "host_auth.api_base_url" in msg_http
    assert "superSecretSshPass" not in msg_http
    assert bot_secret not in msg_http
    assert "[REDACTED]" in msg_http

    # Transport-level exception also appends scrubbed hint
    def failing_transport(*_a: Any) -> HttpResponse:
        raise GitHostError(f"Connection refused for {ssh_remote_with_creds}")

    adapter_transport = BitbucketServerAdapter(
        tmp_path,
        host_auth=HostAuthConfig(provider="bitbucket", flavor="server", token_env="BB_BOT"),
        repo_url=ssh_remote_with_creds,
        http_fn=failing_transport,
        env={"BB_BOT": bot_secret},
    )
    with pytest.raises(GitHostError) as exc_conn:
        adapter_transport.post_comment(pr_number=5, body="hi")
    msg_conn = str(exc_conn.value)
    assert "host_auth.api_base_url" in msg_conn
    assert "superSecretSshPass" not in msg_conn

    # 2. Explicit host_auth.api_base_url takes precedence over ssh:// remote & omits SSH hint
    seen_urls: list[str] = []

    def capture_http(
        _m: str, url: str, _h: dict[str, str], _b: bytes | None, _t: int
    ) -> HttpResponse:
        seen_urls.append(url)
        return HttpResponse(status=500, body=b"server error")

    adapter_with_base = BitbucketServerAdapter(
        tmp_path,
        host_auth=HostAuthConfig(
            provider="bitbucket",
            flavor="server",
            api_base_url="http://bitbucket.corp.internal:7990/bitbucket",
            token_env="BB_BOT",
        ),
        repo_url=ssh_remote_with_creds,
        http_fn=capture_http,
        env={"BB_BOT": bot_secret},
    )
    with pytest.raises(GitHostError) as exc_with_base:
        adapter_with_base.post_comment(pr_number=5, body="hi")
    assert seen_urls == [
        "http://bitbucket.corp.internal:7990/bitbucket/rest/api/1.0/projects/ENG/repos/app/pull-requests/5/comments"
    ]
    assert "Hint: remote uses ssh://" not in str(exc_with_base.value)


def test_bitbucket_rollup_ignores_only_exact_key_inprogress() -> None:
    from forgecruise.hosts.bitbucket_server import rollup_bitbucket_build_statuses
    from forgecruise.models import CheckStatus

    # 1. Exact key match in INPROGRESS -> ignored; preserves empty-set PASSED
    st, summary = rollup_bitbucket_build_statuses(
        [{"key": "forgecruise/verify", "name": "ForgeCruise Verify", "state": "INPROGRESS"}],
        ignored_pending_status_contexts=("forgecruise/verify",),
    )
    assert st == CheckStatus.PASSED
    assert summary == "No status checks configured"

    # 2. Display name match with different key -> NEVER ignored
    st_name_only, _ = rollup_bitbucket_build_statuses(
        [{"key": "external/jenkins", "name": "forgecruise/verify", "state": "INPROGRESS"}],
        ignored_pending_status_contexts=("forgecruise/verify",),
    )
    assert st_name_only == CheckStatus.PENDING

    # 3. FAILED, STOPPED, unknown states, status_error, and external INPROGRESS -> NEVER ignored
    for bad_state, expected in (
        ("FAILED", CheckStatus.FAILED),
        ("STOPPED", CheckStatus.FAILED),
        ("WEIRD_STATE", CheckStatus.PENDING),
    ):
        st_bad, _ = rollup_bitbucket_build_statuses(
            [{"key": "forgecruise/verify", "name": "fc", "state": bad_state}],
            ignored_pending_status_contexts=("forgecruise/verify",),
        )
        assert st_bad == expected

    st_err, _ = rollup_bitbucket_build_statuses(
        [{"key": "forgecruise/verify", "name": "fc", "state": "INPROGRESS"}],
        status_error="build status check unavailable (HTTP 503)",
        ignored_pending_status_contexts=("forgecruise/verify",),
    )
    assert st_err == CheckStatus.PENDING

    st_ext, _ = rollup_bitbucket_build_statuses(
        [
            {"key": "forgecruise/verify", "name": "fc", "state": "INPROGRESS"},
            {"key": "ci/unit", "name": "unit", "state": "INPROGRESS"},
        ],
        ignored_pending_status_contexts=("forgecruise/verify",),
    )
    assert st_ext == CheckStatus.PENDING
