"""Facade/factory `BitbucketAdapter` dispatching to Server or Cloud adapters."""

from __future__ import annotations

import urllib.parse
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Literal

from forgecruise.config import ApprovalPolicyConfig, HostAuthConfig, detect_git_origin_url
from forgecruise.hosts._common import (
    DEFAULT_GIT_TIMEOUT_SEC,
    DEFAULT_HTTP_RETRY_ATTEMPTS,
    DEFAULT_HTTP_RETRY_BASE_DELAY_SEC,
    DEFAULT_HTTP_TIMEOUT_SEC,
    HttpRequestFn,
    SubprocessFn,
)
from forgecruise.hosts.bitbucket_cloud import BitbucketCloudAdapter
from forgecruise.hosts.bitbucket_server import (
    BitbucketServerAdapter,
    parse_bitbucket_remote,
    rollup_bitbucket_build_statuses,
)
from forgecruise.models import MergeStrategy, PullRequestInfo, SpecContract
from forgecruise.workspace import GitRepoLocks

BitbucketFlavor = Literal["server", "cloud"]

# Backward-compatible aliases
_parse_bitbucket_remote = parse_bitbucket_remote
_rollup_build_statuses = rollup_bitbucket_build_statuses


def resolve_bitbucket_flavor(
    repo_root: Path | None,
    *,
    host_auth: HostAuthConfig | None = None,
    repo_url: str | None = None,
) -> BitbucketFlavor:
    """Resolve Bitbucket deployment flavor (`server` or `cloud`) from config and Git origin."""
    if host_auth and host_auth.flavor in {"server", "cloud"}:
        return host_auth.flavor
    api_raw = (host_auth.api_base_url or "").strip() if host_auth else ""
    if api_raw:
        api_host = (urllib.parse.urlparse(api_raw).hostname or "").lower()
        if (
            api_host == "bitbucket.org"
            or api_host.endswith(".bitbucket.org")
            or (not api_host and "bitbucket.org" in api_raw.lower())
        ):
            return "cloud"
        return "server"
    effective_remote = repo_url or (detect_git_origin_url(repo_root) if repo_root else None)
    if effective_remote:
        parsed_base, _proj, _slug = parse_bitbucket_remote(effective_remote)
        if parsed_base:
            remote_host = (urllib.parse.urlparse(parsed_base).hostname or "").lower()
            if remote_host == "bitbucket.org" or remote_host.endswith(".bitbucket.org"):
                return "cloud"
            if remote_host:
                return "server"
    if host_auth and host_auth.project_key:
        return "server"
    return "cloud"


class BitbucketAdapter:
    """Unified `GitHostAdapter` facade selecting Bitbucket Server or Cloud adapters."""

    def __init__(
        self,
        repo_root: Path,
        *,
        host_auth: HostAuthConfig | None = None,
        repo_url: str | None = None,
        git_bin: str = "git",
        push_branch: bool = True,
        http_fn: HttpRequestFn | None = None,
        runner_fn: SubprocessFn | None = None,
        env: Mapping[str, str] | None = None,
        repo_locks: GitRepoLocks | None = None,
        timeout_sec: int = DEFAULT_HTTP_TIMEOUT_SEC,
        git_timeout_sec: int = DEFAULT_GIT_TIMEOUT_SEC,
        http_retry_attempts: int = DEFAULT_HTTP_RETRY_ATTEMPTS,
        http_retry_base_delay_sec: float = DEFAULT_HTTP_RETRY_BASE_DELAY_SEC,
        sleep_fn: Callable[[float], None] | None = None,
        approval_policy: ApprovalPolicyConfig | None = None,
        bot_identities: Iterable[str] = (),
        ignored_pending_status_contexts: Iterable[str] = (),
    ) -> None:
        self.repo_root = repo_root
        self.host_auth = host_auth
        self.repo_url = repo_url
        self.repo_locks = repo_locks or GitRepoLocks()
        self.approval_policy = (
            approval_policy if approval_policy is not None else ApprovalPolicyConfig()
        )
        self._flavor: BitbucketFlavor = resolve_bitbucket_flavor(
            repo_root,
            host_auth=host_auth,
            repo_url=repo_url,
        )
        self._delegate: BitbucketServerAdapter | BitbucketCloudAdapter
        if self._flavor == "server":
            self._delegate = BitbucketServerAdapter(
                repo_root,
                host_auth=host_auth,
                repo_url=repo_url,
                git_bin=git_bin,
                push_branch=push_branch,
                http_fn=http_fn,
                runner_fn=runner_fn,
                env=env,
                repo_locks=self.repo_locks,
                timeout_sec=timeout_sec,
                git_timeout_sec=git_timeout_sec,
                http_retry_attempts=http_retry_attempts,
                http_retry_base_delay_sec=http_retry_base_delay_sec,
                sleep_fn=sleep_fn,
                approval_policy=self.approval_policy,
                bot_identities=bot_identities,
                ignored_pending_status_contexts=ignored_pending_status_contexts,
            )
        else:
            self._delegate = BitbucketCloudAdapter(
                repo_root,
                host_auth=host_auth,
                repo_url=repo_url,
                git_bin=git_bin,
                push_branch=push_branch,
                http_fn=http_fn,
                runner_fn=runner_fn,
                env=env,
                repo_locks=self.repo_locks,
                timeout_sec=timeout_sec,
                git_timeout_sec=git_timeout_sec,
                http_retry_attempts=http_retry_attempts,
                http_retry_base_delay_sec=http_retry_base_delay_sec,
                sleep_fn=sleep_fn,
                approval_policy=self.approval_policy,
                bot_identities=bot_identities,
                ignored_pending_status_contexts=ignored_pending_status_contexts,
            )

    @property
    def flavor(self) -> BitbucketFlavor:
        """Return resolved Bitbucket deployment flavor (`server` or `cloud`)."""
        return self._flavor

    @property
    def delegate(self) -> BitbucketServerAdapter | BitbucketCloudAdapter:
        """Return the concrete `BitbucketServerAdapter` or `BitbucketCloudAdapter` delegate."""
        return self._delegate

    def ensure_branch(self, *, branch_name: str, base_branch: str) -> str:
        """Atomically ensure remote `branch_name` exists from `base_branch` (race-safe)."""
        return self._delegate.ensure_branch(branch_name=branch_name, base_branch=base_branch)

    def ensure_pull_request(
        self,
        *,
        spec: SpecContract,
        branch_name: str,
        target_branch: str,
        head_sha: str,
        body: str,
        force_push: bool = True,
        refresh_number: int | None = None,
    ) -> PullRequestInfo:
        """Push `branch_name` (honoring `force_push`) and create or update the Bitbucket PR."""
        return self._delegate.ensure_pull_request(
            spec=spec,
            branch_name=branch_name,
            target_branch=target_branch,
            head_sha=head_sha,
            body=body,
            force_push=force_push,
            refresh_number=refresh_number,
        )

    def get_pull_request(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> PullRequestInfo | None:
        """Fetch PR state, approvals, build status rollup, and mergeability."""
        return self._delegate.get_pull_request(branch_name=branch_name, pr_number=pr_number)

    def list_open_pull_requests(self, branch_prefix: str = "fc/") -> list[PullRequestInfo]:
        """List open Bitbucket Pull Requests whose source branch starts with `branch_prefix`."""
        return self._delegate.list_open_pull_requests(branch_prefix=branch_prefix)

    def set_commit_status(
        self,
        sha: str,
        state: str,
        context: str,
        description: str = "",
        target_url: str | None = None,
    ) -> None:
        """Publish a Bitbucket Server or Cloud build status for `sha`."""
        self._delegate.set_commit_status(
            sha=sha,
            state=state,
            context=context,
            description=description,
            target_url=target_url,
        )

    def get_failed_checks_log(
        self, *, pr_number: int, head_sha: str, max_bytes: int = 12288
    ) -> str:
        """Fetch bounded UTF-8 failed Bitbucket build-status diagnostics (fail-safe `""`)."""
        return self._delegate.get_failed_checks_log(
            pr_number=pr_number, head_sha=head_sha, max_bytes=max_bytes
        )

    def post_comment(self, *, pr_number: int, body: str) -> None:
        """Publish a review or verification comment on Bitbucket PR `#pr_number` as Bot."""
        self._delegate.post_comment(pr_number=pr_number, body=body)

    def approve_pull_request(
        self, *, pr_number: int, approver: str = "engineer"
    ) -> PullRequestInfo:
        """Approve Bitbucket PR `#pr_number` strictly using the separate `human_token_env`."""
        return self._delegate.approve_pull_request(pr_number=pr_number, approver=approver)

    def merge_pull_request(
        self,
        *,
        pr_number: int,
        target_branch: str,
        commit_title: str,
        merge_strategy: MergeStrategy = MergeStrategy.SQUASH,
        delete_source_branch: bool = True,
        expected_head_sha: str | None = None,
    ) -> str:
        """Merge Bitbucket PR `#pr_number` and refresh target ref."""
        return self._delegate.merge_pull_request(
            pr_number=pr_number,
            target_branch=target_branch,
            commit_title=commit_title,
            merge_strategy=merge_strategy,
            delete_source_branch=delete_source_branch,
            expected_head_sha=expected_head_sha,
        )


__all__ = [
    "BitbucketAdapter",
    "BitbucketCloudAdapter",
    "BitbucketFlavor",
    "BitbucketServerAdapter",
    "resolve_bitbucket_flavor",
]
