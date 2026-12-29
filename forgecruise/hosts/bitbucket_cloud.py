"""Pure-stdlib `BitbucketCloudAdapter` for Bitbucket Cloud REST API 2.0."""

from __future__ import annotations

import contextlib
import json
import urllib.parse
from collections.abc import Iterable, Mapping
from typing import Any

from forgecruise.config import ApprovalPolicyConfig
from forgecruise.hosts._common import (
    GitHostError,
    NormalizedReviewerVerdict,
    approval_time_floor,
    bound_ci_log,
    check_refresh_target,
    evaluate_pr_approval,
    expand_bot_identities,
    push_remote_branch,
    qualifying_approval_dates,
    truncate_utf8,
    validate_commit_sha,
    validate_http_url,
)
from forgecruise.hosts.bitbucket_server import (
    BitbucketBaseAdapter,
    map_bitbucket_build_state,
    map_bitbucket_pr_state,
    parse_bitbucket_remote,
    rollup_bitbucket_build_statuses,
)
from forgecruise.models import (
    MergeStrategy,
    PullRequestInfo,
    PullRequestState,
    SpecContract,
)

_BB_FAILED_STATES = frozenset({"FAILED", "STOPPED"})
_MAX_PAGES = 50


def _normalize_cloud_api_base(raw_base: str) -> str:
    stripped = raw_base.strip().rstrip("/")
    if not stripped:
        return "https://api.bitbucket.org/2.0"
    if stripped.endswith("/2.0"):
        return stripped
    return f"{stripped}/2.0"


def _is_cloud_pr_approved(
    pr_data: Mapping[str, Any],
    *,
    approval_policy: ApprovalPolicyConfig | None = None,
    bot_identities: Iterable[str] = (),
) -> bool:
    participants = pr_data.get("participants")
    if not isinstance(participants, list):
        return False

    bot_identities = tuple(bot_identities)
    bot_accounts = approval_policy.bot_accounts if approval_policy else ()
    bot_names = expand_bot_identities((*bot_identities, *bot_accounts))
    verdicts: list[NormalizedReviewerVerdict] = []
    for entry in participants:
        if not isinstance(entry, Mapping):
            return False
        state = str(entry.get("state") or "").strip().lower()
        blocking_veto = state == "changes_requested"
        is_approved = (entry.get("approved") is True or state == "approved") and not blocking_veto

        user = entry.get("user")
        actors_list: list[str] = []
        is_bot = False
        ambiguous = False
        if user is not None:
            if not isinstance(user, Mapping):
                ambiguous = True
            else:
                for key in ("uuid", "account_id"):
                    raw_val = user.get(key)
                    if raw_val is None:
                        continue
                    if not isinstance(raw_val, str):
                        ambiguous = True
                        continue
                    cleaned = raw_val.strip()
                    if cleaned:
                        actors_list.append(cleaned)
                user_type = str(user.get("type") or "").strip().lower()
                # Mutable nicknames can exclude known bots, never authorize an approval.
                nickname = str(user.get("nickname") or "").strip().lower()
                is_bot = (
                    user_type in {"bot", "app", "app_user", "service"}
                    or nickname in bot_names
                    or nickname.endswith("[bot]")
                    or any(a.lower().endswith("[bot]") for a in actors_list)
                )

        verdicts.append(
            NormalizedReviewerVerdict(
                actors=tuple(actors_list),
                approved=is_approved,
                blocking_veto=blocking_veto,
                is_bot=is_bot,
                ambiguous_actor=ambiguous,
            )
        )

    return evaluate_pr_approval(
        verdicts,
        policy=approval_policy,
        bot_identities=bot_identities,
    )


def _same_origin(url_a: str, url_b: str) -> bool:
    parsed_a = validate_http_url(url_a)
    parsed_b = validate_http_url(url_b)
    port_a = parsed_a.port or (443 if parsed_a.scheme.lower() == "https" else 80)
    port_b = parsed_b.port or (443 if parsed_b.scheme.lower() == "https" else 80)
    return (
        parsed_a.scheme.lower() == parsed_b.scheme.lower()
        and (parsed_a.hostname or "").lower() == (parsed_b.hostname or "").lower()
        and port_a == port_b
    )


class BitbucketCloudAdapter(BitbucketBaseAdapter):
    """`GitHostAdapter` for Bitbucket Cloud (REST API 2.0)."""

    def _resolve_target(self) -> tuple[str, str, str, str]:
        remote = self._effective_remote_url()
        _parsed_base, parsed_ws, parsed_slug = (
            parse_bitbucket_remote(remote) if remote else (None, None, None)
        )
        api_base = (
            _normalize_cloud_api_base(self.host_auth.api_base_url)
            if self.host_auth and self.host_auth.api_base_url
            else "https://api.bitbucket.org/2.0"
        )
        web_base = "https://bitbucket.org"
        workspace = (
            (self.host_auth.namespace if self.host_auth else None)
            or (self.host_auth.project_key if self.host_auth else None)
            or parsed_ws
        )
        repo_slug = (self.host_auth.repo_slug if self.host_auth else None) or parsed_slug
        if not workspace or not repo_slug:
            raise GitHostError(
                "Bitbucket Cloud requires `host_auth.namespace` (workspace) and "
                "`host_auth.repo_slug` (or a parseable `repo_url`)."
            )
        return api_base, web_base, workspace, repo_slug

    def _repo_prefix(self) -> tuple[str, str, str, str, str]:
        api_base, web_base, workspace, repo_slug = self._resolve_target()
        enc_ws = urllib.parse.quote(workspace, safe="")
        enc_slug = urllib.parse.quote(repo_slug, safe="")
        repo_api = f"{api_base}/repositories/{enc_ws}/{enc_slug}"
        return api_base, web_base, workspace, repo_slug, repo_api

    def _canonical_pr_url(
        self, pr_data: Mapping[str, Any], pr_id: int, web_base: str, ws: str, slug: str
    ) -> str:
        links = pr_data.get("links")
        if isinstance(links, Mapping):
            html_link = links.get("html")
            if isinstance(html_link, Mapping):
                href = str(html_link.get("href") or "").strip()
                if href and "/2.0/repositories/" not in href:
                    return href
        enc_ws = urllib.parse.quote(ws, safe="")
        enc_slug = urllib.parse.quote(slug, safe="")
        return f"{web_base}/{enc_ws}/{enc_slug}/pull-requests/{pr_id}"

    def _paginate_values(
        self,
        initial_url: str,
        *,
        strict: bool = False,
        max_pages: int = _MAX_PAGES,
    ) -> tuple[list[dict[str, Any]] | None, str | None]:
        """Paginate Bitbucket Cloud 2.0 `{values, next}` endpoints with origin validation."""

        def incomplete(reason: str) -> tuple[None, str]:
            if strict:
                raise GitHostError(f"Incomplete Bitbucket Cloud pagination: {reason}")
            return None, reason

        collected: list[dict[str, Any]] = []
        current_url: str | None = initial_url
        seen_urls: set[str] = set()

        for _ in range(max_pages):
            if not current_url or current_url in seen_urls:
                return incomplete("pagination cycle")
            seen_urls.add(current_url)
            resp = self._api_request("GET", current_url)
            if not (200 <= resp.status < 300):
                if strict:
                    detail = self._scrub(resp.text.strip() or f"HTTP {resp.status}")
                    raise GitHostError(
                        f"Bitbucket Cloud API GET failed (HTTP {resp.status}): {detail}"
                    )
                return None, f"HTTP {resp.status}"
            if not resp.body:
                return incomplete("empty pagination response")
            try:
                payload = resp.json()
            except json.JSONDecodeError as exc:
                if strict:
                    raise GitHostError(
                        self._scrub(f"Invalid JSON from Bitbucket Cloud API: {exc}")
                    ) from exc
                return None, "invalid JSON"

            values = payload.get("values") if isinstance(payload, Mapping) else None
            if not isinstance(values, list):
                if strict and len(seen_urls) == 1:
                    raise GitHostError("Expected 'values' array from Bitbucket Cloud API")
                return incomplete("unexpected response")

            collected.extend(dict(item) for item in values if isinstance(item, Mapping))

            raw_next = payload.get("next") if isinstance(payload, Mapping) else None
            if isinstance(raw_next, str) and raw_next.strip():
                candidate = raw_next.strip()
                if not _same_origin(initial_url, candidate):
                    raise GitHostError(
                        "Refusing cross-origin pagination URL returned by Bitbucket Cloud API"
                    )
                current_url = candidate
            elif raw_next is not None:
                return incomplete("invalid next link")
            else:
                break
        else:
            return incomplete("pagination limit")

        return collected, None

    def _fetch_build_statuses(
        self, repo_api: str, sha: str
    ) -> tuple[list[dict[str, Any]] | None, str | None]:
        """Paginate Bitbucket Cloud commit build statuses fail-closed."""
        if not sha:
            return [], None
        url = f"{repo_api}/commit/{urllib.parse.quote(sha, safe='')}/statuses"
        values, err = self._paginate_values(url, strict=False)
        if err is not None:
            return None, f"build status check unavailable ({err})"
        return values or [], None

    def _is_mergeable(self, repo_api: str, pr_id: int, state: PullRequestState) -> bool:
        """Detect Bitbucket Cloud PR merge conflicts via the 2.0 `/diffstat` endpoint."""
        if state != PullRequestState.OPEN:
            return True
        values, err = self._paginate_values(
            f"{repo_api}/pullrequests/{pr_id}/diffstat",
            strict=False,
        )
        if err is not None or values is None:
            # Fail-closed when conflict status cannot be verified
            return False
        for entry in values:
            entry_status = str(entry.get("status") or "").strip().lower()
            if "conflict" in entry_status:
                return False
        return True

    def _full_head(self, repo_api: str, raw: str) -> str:
        if len(raw) != 12:
            return raw
        short = validate_commit_sha(raw)
        data = self._api_json("GET", f"{repo_api}/commit/{short}")
        sha = data.get("hash") if isinstance(data, Mapping) else None
        if not isinstance(sha, str) or len(sha) != 40 or not sha.startswith(short):
            raise GitHostError("Cannot verify abbreviated Bitbucket Cloud commit")
        return validate_commit_sha(sha)

    def _approval_activity(self, repo_api: str, pr_id: int) -> Iterable[tuple[Any, Any]]:
        activities, _ = self._paginate_values(f"{repo_api}/pullrequests/{pr_id}/activity")
        for item in activities or ():
            approval = item.get("approval")
            if isinstance(approval, Mapping):
                yield approval.get("user"), approval.get("date")

    def _hydrate_pr(self, pr_data: Mapping[str, Any]) -> PullRequestInfo:
        _api, web_base, workspace, repo_slug, repo_api = self._repo_prefix()
        pr_id = int(pr_data["id"])
        source = pr_data.get("source")
        dest = pr_data.get("destination")
        branch_name = ""
        head_sha = ""
        if isinstance(source, Mapping):
            br = source.get("branch")
            if isinstance(br, Mapping):
                branch_name = str(br.get("name") or "")
            commit = source.get("commit")
            if isinstance(commit, Mapping):
                head_sha = self._full_head(repo_api, str(commit.get("hash") or ""))
        target_branch = ""
        if isinstance(dest, Mapping):
            br = dest.get("branch")
            if isinstance(br, Mapping):
                target_branch = str(br.get("name") or "")

        state = map_bitbucket_pr_state(pr_data.get("state"))
        approved = _is_cloud_pr_approved(
            pr_data,
            approval_policy=self.approval_policy,
            bot_identities=self._effective_bot_identities(),
        )
        statuses, status_error = self._fetch_build_statuses(repo_api, head_sha)
        checks_status, checks_summary = rollup_bitbucket_build_statuses(
            statuses,
            status_error=status_error,
            ignored_pending_status_contexts=self.ignored_pending_status_contexts,
        )
        mergeable = self._is_mergeable(repo_api, pr_id, state)
        merge_sha: str | None = None
        if state == PullRequestState.MERGED:
            mc = pr_data.get("merge_commit")
            if isinstance(mc, Mapping):
                commit_hash = mc.get("hash")
                if isinstance(commit_hash, str) and commit_hash.strip():
                    merge_sha = commit_hash.strip()

            if not merge_sha:
                raise GitHostError(f"Bitbucket Cloud PR #{pr_id} has no confirmed merge commit")
        web_url = self._canonical_pr_url(pr_data, pr_id, web_base, workspace, repo_slug)
        return PullRequestInfo(
            number=pr_id,
            url=web_url,
            branch_name=branch_name,
            target_branch=target_branch,
            head_sha=head_sha,
            merge_sha=merge_sha,
            state=state,
            approved=approved,
            approval_time_floor=approval_time_floor(
                pr_data.get("created_on"),
                qualifying_approval_dates(
                    (
                        item
                        for item in pr_data["participants"]
                        if _is_cloud_pr_approved(
                            {"participants": [item]},
                            approval_policy=self.approval_policy,
                            bot_identities=self._effective_bot_identities(),
                        )
                    ),
                    date_key="participated_on",
                    actor_key="uuid",
                    history=lambda: self._approval_activity(repo_api, pr_id),
                )
                if approved
                else (),
            ),
            checks_status=checks_status,
            checks_summary=checks_summary,
            mergeable=mergeable,
        )

    def _find_raw_pr(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> dict[str, Any] | None:
        _api, _web, _ws, _slug, repo_api = self._repo_prefix()
        if pr_number is not None:
            data = self._api_json("GET", f"{repo_api}/pullrequests/{pr_number}", allow_404=True)
            return dict(data) if isinstance(data, Mapping) else None

        escaped = branch_name.replace('"', '\\"')
        query = urllib.parse.quote(f'source.branch.name="{escaped}"', safe="")

        for state_params in ("state=OPEN", "state=MERGED&state=DECLINED"):
            values, _err = self._paginate_values(
                f"{repo_api}/pullrequests?{state_params}&q={query}&pagelen=50",
                strict=True,
            )
            if not values:
                continue
            for item in values:
                src = item.get("source")
                br = src.get("branch") if isinstance(src, Mapping) else None
                if isinstance(br, Mapping) and str(br.get("name") or "") == branch_name:
                    if "participants" not in item and item.get("id") is not None:
                        full = self._api_json(
                            "GET", f"{repo_api}/pullrequests/{int(item['id'])}", allow_404=True
                        )
                        if isinstance(full, Mapping):
                            return dict(full)
                    return dict(item)
        return None

    def get_pull_request(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> PullRequestInfo | None:
        """Fetch Bitbucket Cloud PR state, approvals, build statuses, and diffstat conflicts."""
        raw = self._find_raw_pr(branch_name=branch_name, pr_number=pr_number)
        return self._hydrate_pr(raw) if raw is not None else None

    def list_open_pull_requests(self, branch_prefix: str = "fc/") -> list[PullRequestInfo]:
        """List all open Bitbucket Cloud Pull Requests matching `branch_prefix`."""
        _api, _web, _ws, _slug, repo_api = self._repo_prefix()
        values, _err = self._paginate_values(
            f"{repo_api}/pullrequests?state=OPEN&pagelen=50",
            strict=True,
        )
        results: list[PullRequestInfo] = []
        for item in values or []:
            src = item.get("source")
            br = src.get("branch") if isinstance(src, Mapping) else None
            from_name = str(br.get("name") or "") if isinstance(br, Mapping) else ""
            if branch_prefix and not from_name.startswith(branch_prefix):
                continue
            hydrated_src: Mapping[str, Any] = item
            if "participants" not in item and item.get("id") is not None:
                full = self._api_json(
                    "GET", f"{repo_api}/pullrequests/{int(item['id'])}", allow_404=True
                )
                if isinstance(full, Mapping):
                    hydrated_src = full
            pr = self._hydrate_pr(hydrated_src)
            if pr.state == PullRequestState.OPEN:
                results.append(pr)

        results.sort(key=lambda item: item.number)
        return results

    def _update_existing_pr(
        self,
        *,
        repo_api: str,
        pr_id: int,
        branch_name: str,
        target_branch: str,
        title: str,
        body: str,
        close_source_branch: bool = True,
    ) -> PullRequestInfo:
        updated = self._api_json(
            "PUT",
            f"{repo_api}/pullrequests/{pr_id}",
            payload={
                "title": title,
                "description": body,
                "destination": {"branch": {"name": target_branch}},
                "close_source_branch": close_source_branch,
            },
        )
        if isinstance(updated, Mapping) and "id" in updated:
            return self._hydrate_pr(updated)
        refreshed = self.get_pull_request(branch_name=branch_name, pr_number=pr_id)
        if refreshed is None:
            raise GitHostError(f"Bitbucket Cloud PR #{pr_id} disappeared after update")
        return refreshed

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
        """Push `branch_name` and create or update the Bitbucket Cloud PR (handling 409)."""
        push_remote_branch(
            branch_name=branch_name,
            head_sha=head_sha,
            force_push=force_push,
            push_branch=self.push_branch and refresh_number is None,
            repo_locks=self.repo_locks,
            run_git=self._exec_git,
        )

        title = f"{spec.id}: {spec.title}"
        close_source_branch = not spec.is_promotion
        _api, _web, _ws, _slug, repo_api = self._repo_prefix()
        existing = self._find_raw_pr(branch_name=branch_name)
        if refresh_number is not None:
            check_refresh_target(
                self._hydrate_pr(existing) if existing is not None else None,
                refresh_number,
                branch_name,
                target_branch,
                head_sha,
            )
        if existing is not None and map_bitbucket_pr_state(existing.get("state")) == (
            PullRequestState.OPEN
        ):
            return self._update_existing_pr(
                repo_api=repo_api,
                pr_id=int(existing["id"]),
                branch_name=branch_name,
                target_branch=target_branch,
                title=title,
                body=body,
                close_source_branch=close_source_branch,
            )

        create_resp = self._api_request(
            "POST",
            f"{repo_api}/pullrequests",
            payload={
                "title": title,
                "description": body,
                "source": {"branch": {"name": branch_name}},
                "destination": {"branch": {"name": target_branch}},
                "close_source_branch": close_source_branch,
            },
        )
        if create_resp.status == 409:
            race_existing = self._find_raw_pr(branch_name=branch_name)
            if race_existing is not None and map_bitbucket_pr_state(race_existing.get("state")) == (
                PullRequestState.OPEN
            ):
                return self._update_existing_pr(
                    repo_api=repo_api,
                    pr_id=int(race_existing["id"]),
                    branch_name=branch_name,
                    target_branch=target_branch,
                    title=title,
                    body=body,
                    close_source_branch=close_source_branch,
                )

        if not (200 <= create_resp.status < 300):
            detail = self._scrub(create_resp.text.strip() or f"HTTP {create_resp.status}")
            raise GitHostError(
                f"Bitbucket Cloud PR creation failed (HTTP {create_resp.status}): {detail}"
            )
        try:
            created = create_resp.json() if create_resp.body else {}
        except json.JSONDecodeError as exc:
            raise GitHostError(
                self._scrub(f"Invalid JSON from Bitbucket Cloud PR create: {exc}")
            ) from exc

        if isinstance(created, Mapping) and "id" in created:
            return self._hydrate_pr(created)
        fetched = self.get_pull_request(branch_name=branch_name)
        if fetched is None:
            raise GitHostError(
                f"Bitbucket Cloud PR for branch {branch_name!r} not visible after creation"
            )
        return fetched

    def get_failed_checks_log(
        self, *, pr_number: int, head_sha: str, max_bytes: int = 12288
    ) -> str:
        """Fetch bounded UTF-8 failed Bitbucket Cloud build-status diagnostics."""
        if max_bytes <= 0:
            return ""
        try:
            pr = self.get_pull_request(branch_name="", pr_number=pr_number)
            if pr is None:
                return ""
            wanted_sha = head_sha.strip()
            if (
                wanted_sha
                and pr.head_sha
                and not (pr.head_sha.startswith(wanted_sha) or wanted_sha.startswith(pr.head_sha))
            ):
                return ""
            effective_sha = wanted_sha or pr.head_sha
            if not effective_sha:
                return ""

            _api, _web, _ws, _slug, repo_api = self._repo_prefix()
            statuses, _err = self._fetch_build_statuses(repo_api, effective_sha)
            if not statuses:
                return ""

            lines: list[str] = []
            for entry in statuses:
                state = str(entry.get("state") or "").strip().upper()
                if state not in _BB_FAILED_STATES:
                    continue
                name = str(entry.get("name") or entry.get("key") or "build").strip() or "build"
                desc = str(entry.get("description") or "").strip()
                url = str(entry.get("url") or "").strip()
                line = f"[Bitbucket build status] {name} ({state})"
                if desc:
                    line += f": {desc}"
                if url:
                    line += f" ({url})"
                lines.append(self._scrub(line))

            if not lines:
                return ""
            raw_text = "\n".join(lines)
            bounded = bound_ci_log(
                raw_text, max_bytes=max_bytes, extra_secrets=self._known_secrets()
            )
            return truncate_utf8(self._scrub(bounded), max_bytes)
        except Exception:
            return ""

    def post_comment(self, *, pr_number: int, body: str) -> None:
        """Publish a review or verification comment on Bitbucket Cloud PR `#pr_number`."""
        _api, _web, _ws, _slug, repo_api = self._repo_prefix()
        self._api_json(
            "POST",
            f"{repo_api}/pullrequests/{pr_number}/comments",
            payload={"content": {"raw": body}},
        )

    def approve_pull_request(
        self, *, pr_number: int, approver: str = "engineer"
    ) -> PullRequestInfo:
        """Approve Bitbucket Cloud PR `#pr_number` using `human_token_env`."""
        _ = approver
        _api, _web, _ws, _slug, repo_api = self._repo_prefix()
        self._api_json(
            "POST",
            f"{repo_api}/pullrequests/{pr_number}/approve",
            payload={},
            use_human_token=True,
        )
        refreshed = self.get_pull_request(branch_name="", pr_number=pr_number)
        if refreshed is None:
            raise GitHostError(f"Bitbucket Cloud PR #{pr_number} not found after human approval")
        return refreshed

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
        """Merge Bitbucket Cloud PR `#pr_number` and refresh `origin/<target_branch>`."""
        strategy_map = {
            MergeStrategy.SQUASH: "squash",
            MergeStrategy.MERGE: "merge_commit",
            MergeStrategy.REBASE: "fast_forward",
        }
        bb_strategy = strategy_map.get(merge_strategy)
        if bb_strategy is None:
            raise GitHostError(
                f"MergeStrategy.{merge_strategy.name} ({merge_strategy.value!r}) is not supported "
                "by Bitbucket Cloud; use 'squash', 'merge', or 'rebase'."
            )
        with self.repo_locks.merge_branch(target_branch):
            _api, _web, _ws, _slug, repo_api = self._repo_prefix()
            if expected_head_sha is not None:
                current = self._find_raw_pr(branch_name="", pr_number=pr_number)
                destination = current.get("destination") if current else None
                branch = destination.get("branch") if isinstance(destination, Mapping) else None
                if not isinstance(branch, Mapping) or branch.get("name") != target_branch:
                    raise GitHostError(f"Bitbucket Cloud PR #{pr_number} target changed")
                source = current.get("source") if current else None
                commit = source.get("commit") if isinstance(source, Mapping) else None
                if (
                    not isinstance(commit, Mapping)
                    or self._full_head(repo_api, str(commit.get("hash") or "")) != expected_head_sha
                ):
                    raise GitHostError(f"Bitbucket Cloud PR #{pr_number} source head SHA changed")
            resp = self._api_request(
                "POST",
                f"{repo_api}/pullrequests/{pr_number}/merge",
                payload={
                    "type": "pullrequest",
                    "message": commit_title,
                    "close_source_branch": delete_source_branch,
                    "merge_strategy": bb_strategy,
                },
            )

            if resp.status == 202 or not 200 <= resp.status < 300:
                raise GitHostError(
                    f"Bitbucket Cloud PR #{pr_number} merge unconfirmed (HTTP {resp.status})"
                )
            try:
                merged = resp.json()
            except json.JSONDecodeError as exc:
                raise GitHostError("Invalid Bitbucket Cloud merge response") from exc
            mc = (
                merged.get("merge_commit")
                if isinstance(merged, Mapping) and merged.get("state") == "MERGED"
                else None
            )
            sha = mc.get("hash") if isinstance(mc, Mapping) else None
            if not isinstance(sha, str) or not sha.strip():
                raise GitHostError(f"Bitbucket Cloud PR #{pr_number} merge not confirmed")
            if self.push_branch and target_branch:
                with contextlib.suppress(GitHostError), self.repo_locks.git_admin():
                    self._exec_git(["fetch", "origin", target_branch], check=False)
            return sha.strip()

    def set_commit_status(
        self,
        sha: str,
        state: str,
        context: str,
        description: str = "",
        target_url: str | None = None,
    ) -> None:
        """Publish a Bitbucket Cloud build status for `sha`."""
        clean_sha = validate_commit_sha(sha)
        clean_context = context.strip()
        if not clean_context:
            raise GitHostError("Commit status context cannot be empty")

        bb_state = map_bitbucket_build_state(state)
        _api, web_base, workspace, repo_slug, repo_api = self._repo_prefix()
        enc_ws = urllib.parse.quote(workspace, safe="")
        enc_slug = urllib.parse.quote(repo_slug, safe="")
        fallback_url = f"{web_base}/{enc_ws}/{enc_slug}/commits/{clean_sha}"
        payload: dict[str, Any] = {
            "state": bb_state,
            "key": clean_context,
            "name": clean_context,
            "url": target_url or fallback_url,
        }
        if description:
            payload["description"] = description[:255]
        self._api_json(
            "POST",
            f"{repo_api}/commit/{urllib.parse.quote(clean_sha, safe='')}/statuses/build",
            payload=payload,
        )
