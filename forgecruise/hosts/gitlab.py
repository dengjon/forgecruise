"""Pure-stdlib `GitLabAdapter` for GitLab SaaS and Self-Managed REST API v4."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import time
import urllib.parse
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from forgecruise.config import ApprovalPolicyConfig, HostAuthConfig, detect_git_origin_url
from forgecruise.hosts._common import (
    DEFAULT_GIT_TIMEOUT_SEC,
    DEFAULT_HTTP_RETRY_ATTEMPTS,
    DEFAULT_HTTP_RETRY_BASE_DELAY_SEC,
    DEFAULT_HTTP_TIMEOUT_SEC,
    NormalizedReviewerVerdict,
    SubprocessFn,
    approval_time_floor,
    bound_ci_log,
    check_refresh_target,
    default_http_request,
    ensure_remote_branch,
    evaluate_pr_approval,
    execute_http_with_retry,
    is_non_http_remote,
    normalize_ignored_pending_contexts,
    push_remote_branch,
    qualifying_approval_dates,
    run_host_git,
    scrub_secrets,
    truncate_utf8,
    validate_commit_sha,
)
from forgecruise.hosts._common import GitHostError as GitHostError
from forgecruise.hosts._common import HttpRequestFn as HttpRequestFn
from forgecruise.hosts._common import HttpResponse as HttpResponse
from forgecruise.models import (
    CheckStatus,
    MergeStrategy,
    PullRequestInfo,
    PullRequestState,
    SpecContract,
)
from forgecruise.workspace import GitRepoLocks

# Backward-compatible re-exports
_default_http_request = default_http_request
_scrub_secrets = scrub_secrets

_GITLAB_FAILED_STATUSES = frozenset({"failed", "canceled", "cancelled"})
_GITLAB_PENDING_STATUSES = frozenset(
    {"pending", "running", "created", "waiting_for_resource", "preparing", "scheduled"}
)
_GITLAB_PASSED_STATUSES = frozenset({"success", "manual", "skipped"})
_GITLAB_CONFLICT_MERGE_STATUSES = frozenset(
    {"cannot_be_merged", "cannot_be_merged_recheck", "conflict"}
)
_MAX_PAGES = 50


def _parse_gitlab_remote(
    remote_url: str, *, base_subpath: str = ""
) -> tuple[str | None, str | None]:
    """Extract `(web_base_url, project_path)` from an HTTPS or SSH GitLab remote URL.

    When `base_subpath` (e.g. `"gitlab"` from a reverse-proxy URL `https://host/gitlab`) is
    supplied, preserves it in `web_base_url` and strips it from `project_path`.
    """
    cleaned = remote_url.strip()
    if not cleaned:
        return None, None

    norm_subpath = base_subpath.strip("/")

    def _strip_subpath(path_part: str) -> str:
        clean_path = path_part.strip("/").removesuffix(".git")
        if norm_subpath and clean_path.startswith(f"{norm_subpath}/"):
            return clean_path[len(norm_subpath) + 1 :]
        return clean_path

    # SCP-like syntax: git@gitlab.example.com:group/sub/repo.git
    scp_match = re.match(r"^(?:[^@/\s]+@)?([^:/\s]+):(.+)$", cleaned)
    if scp_match and "://" not in cleaned:
        host = scp_match.group(1)
        web_base = f"https://{host}/{norm_subpath}" if norm_subpath else f"https://{host}"
        path_part = _strip_subpath(scp_match.group(2))
        return web_base, (path_part or None)

    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme in {"http", "https", "ssh"} and parsed.hostname:
        scheme = parsed.scheme if parsed.scheme in {"http", "https"} else "https"
        netloc = parsed.hostname
        if parsed.scheme in {"http", "https"} and parsed.port:
            netloc = f"{parsed.hostname}:{parsed.port}"
        web_base = f"{scheme}://{netloc}/{norm_subpath}" if norm_subpath else f"{scheme}://{netloc}"
        path_part = _strip_subpath(parsed.path)
        return web_base, (path_part or None)

    return None, None


def _normalize_gitlab_api_base(raw_base: str) -> str:
    stripped = raw_base.strip().rstrip("/")
    if not stripped:
        return "https://gitlab.com/api/v4"
    if stripped.endswith("/api/v4"):
        return stripped
    return f"{stripped}/api/v4"


def _normalize_gitlab_user_id(raw: Any) -> int | str | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return None
        return int(cleaned) if cleaned.isdigit() else cleaned
    return None


def _is_gitlab_mr_approved(
    approvals_data: Mapping[str, Any] | None,
    mr_data: Mapping[str, Any] | None = None,
    *,
    approval_policy: ApprovalPolicyConfig | None = None,
    bot_identities: Iterable[str] = (),
) -> bool:
    author_id: int | str | None = None
    author_username: str | None = None
    if isinstance(mr_data, Mapping):
        detailed = str(mr_data.get("detailed_merge_status") or "").strip().lower()
        if detailed == "requested_changes":
            return False
        reviewers = mr_data.get("reviewers")
        if isinstance(reviewers, list):
            for reviewer in reviewers:
                if not isinstance(reviewer, Mapping):
                    continue
                for state_key in ("state", "review_state"):
                    r_state = str(reviewer.get(state_key) or "").strip().lower()
                    if r_state == "requested_changes":
                        return False
        raw_author = mr_data.get("author")
        if raw_author is not None:
            if not isinstance(raw_author, Mapping):
                return False
            author_id = _normalize_gitlab_user_id(raw_author.get("id"))
            raw_author_username = raw_author.get("username")
            if raw_author_username is not None and not isinstance(raw_author_username, str):
                return False
            if isinstance(raw_author_username, str) and raw_author_username.strip():
                author_username = raw_author_username.strip().lower()

    if not isinstance(approvals_data, Mapping):
        return False
    if approvals_data.get("changes_requested") is True:
        return False
    approved_by = approvals_data.get("approved_by")
    if not isinstance(approved_by, list) or len(approved_by) == 0:
        return False
    if approvals_data.get("approved") is False:
        return False
    approvals_left = approvals_data.get("approvals_left")
    if approvals_left is not None:
        try:
            if int(approvals_left) > 0:
                return False
        except (TypeError, ValueError):
            pass

    verdicts: list[NormalizedReviewerVerdict] = []
    for entry in approved_by:
        if not isinstance(entry, Mapping):
            verdicts.append(
                NormalizedReviewerVerdict(actors=(), approved=True, ambiguous_actor=True)
            )
            continue
        user = entry.get("user")
        if user is None:
            verdicts.append(NormalizedReviewerVerdict(actors=(), approved=True))
            continue
        if not isinstance(user, Mapping):
            verdicts.append(
                NormalizedReviewerVerdict(actors=(), approved=True, ambiguous_actor=True)
            )
            continue
        raw_username = user.get("username")
        if raw_username is not None and not isinstance(raw_username, str):
            ambiguous = True
            username = ""
        else:
            ambiguous = False
            username = raw_username.strip() if isinstance(raw_username, str) else ""
        approver_id = _normalize_gitlab_user_id(user.get("id"))
        is_self_approval = (
            author_id is not None and approver_id is not None and approver_id == author_id
        ) or (
            author_username is not None and bool(username) and username.lower() == author_username
        )
        is_bot = user.get("bot") is True or username.lower().endswith("[bot]")
        actors = (username,) if username else ()
        verdicts.append(
            NormalizedReviewerVerdict(
                actors=actors,
                approved=not is_self_approval,
                blocking_veto=False,
                is_bot=is_bot,
                ambiguous_actor=ambiguous,
            )
        )

    return evaluate_pr_approval(
        verdicts,
        policy=approval_policy,
        bot_identities=bot_identities,
    )


def _rollup_gitlab_checks(
    head_pipeline: Mapping[str, Any] | None,
    commit_statuses: list[dict[str, Any]] | None,
    *,
    status_error: str | None = None,
    ignored_pending_status_contexts: Iterable[str] = (),
) -> tuple[CheckStatus, str]:
    ignored_contexts = normalize_ignored_pending_contexts(ignored_pending_status_contexts)
    failed_names: list[str] = []
    pending_names: list[str] = []
    total_checks = 0

    if status_error:
        total_checks += 1
        pending_names.append(status_error)

    if isinstance(head_pipeline, Mapping):
        pipe_status = str(head_pipeline.get("status") or "").strip().lower()
        if pipe_status:
            total_checks += 1
            pipe_id = head_pipeline.get("id")
            pipe_label = f"pipeline #{pipe_id}" if pipe_id is not None else "pipeline"
            if pipe_status in _GITLAB_FAILED_STATUSES:
                failed_names.append(f"{pipe_label} ({pipe_status})")
            elif pipe_status not in _GITLAB_PASSED_STATUSES:
                # Fail-closed: known pending AND unknown statuses both block merge as PENDING
                pending_names.append(f"{pipe_label} ({pipe_status})")

    # Deduplicate commit statuses by name (highest ID / latest entry wins)
    latest_by_name: dict[str, dict[str, Any]] = {}
    if commit_statuses:
        for entry in commit_statuses:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or entry.get("context") or "status").strip() or "status"
            existing = latest_by_name.get(name)
            if existing is None:
                latest_by_name[name] = entry
            else:
                old_id = existing.get("id")
                new_id = entry.get("id")
                if not isinstance(old_id, int) or (isinstance(new_id, int) and new_id >= old_id):
                    latest_by_name[name] = entry

    for name, entry in latest_by_name.items():
        status = str(entry.get("status") or "").strip().lower()
        if not status:
            continue
        raw_entry_name = entry.get("name")
        exact_name = raw_entry_name.strip() if isinstance(raw_entry_name, str) else ""
        if status in {"pending", "running"} and exact_name and exact_name in ignored_contexts:
            continue
        total_checks += 1
        if status in _GITLAB_FAILED_STATUSES:
            failed_names.append(name)
        elif status not in _GITLAB_PASSED_STATUSES:
            # Fail-closed: map unknown statuses to PENDING, never PASSED
            pending_names.append(name)

    if total_checks == 0:
        return CheckStatus.PASSED, "No status checks configured"
    if failed_names:
        return CheckStatus.FAILED, f"Failed checks: {', '.join(failed_names)}"
    if pending_names:
        return CheckStatus.PENDING, f"Pending checks: {', '.join(pending_names)}"
    return CheckStatus.PASSED, f"{total_checks} check(s) green"


def _is_gitlab_mr_mergeable(data: Mapping[str, Any]) -> bool:
    if data.get("has_conflicts") is True:
        return False
    detailed = str(data.get("detailed_merge_status") or "").strip().lower()
    if detailed in {"conflict", "broken_status"}:
        return False
    merge_status = str(data.get("merge_status") or "").strip().lower()
    return merge_status not in _GITLAB_CONFLICT_MERGE_STATUSES


def _map_gitlab_state(raw_state: Any) -> PullRequestState:
    lowered = str(raw_state or "opened").strip().lower()
    if lowered == "merged":
        return PullRequestState.MERGED
    if lowered in {"closed", "locked"}:
        return PullRequestState.CLOSED
    return PullRequestState.OPEN


def _shas_match(sha_a: str, sha_b: str) -> bool:
    a = sha_a.strip().lower()
    b = sha_b.strip().lower()
    if not a or not b:
        return True
    return a.startswith(b) or b.startswith(a)


def _extract_next_page(headers: Mapping[str, str]) -> int | None:
    for key, val in headers.items():
        if key.lower() == "x-next-page":
            stripped = val.strip()
            if stripped.isdigit() and int(stripped) >= 2:
                return int(stripped)
            return None
    return None


class GitLabAdapter:
    """Pure-stdlib `GitHostAdapter` for GitLab SaaS and Self-Managed REST API v4."""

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
        rebase_poll_interval_sec: float = 1.0,
        rebase_timeout_sec: float = 60.0,
        sleep_fn: Callable[[float], None] | None = None,
        approval_policy: ApprovalPolicyConfig | None = None,
        bot_identities: Iterable[str] = (),
        ignored_pending_status_contexts: Iterable[str] = (),
    ) -> None:
        self.repo_root = repo_root
        self.host_auth = host_auth
        self.repo_url = repo_url
        self.git_bin = shutil.which(git_bin) or git_bin
        self.push_branch = push_branch
        self._http_fn: HttpRequestFn = http_fn or default_http_request
        self._runner_fn: SubprocessFn = runner_fn or subprocess.run
        self._env_override = env
        self.repo_locks = repo_locks or GitRepoLocks()
        self.timeout_sec = timeout_sec
        self.git_timeout_sec = git_timeout_sec
        self.http_retry_attempts = max(1, int(http_retry_attempts))
        self.http_retry_base_delay_sec = max(0.0, float(http_retry_base_delay_sec))
        self.rebase_poll_interval_sec = rebase_poll_interval_sec
        self.rebase_timeout_sec = rebase_timeout_sec
        self._sleep_fn: Callable[[float], None] = sleep_fn or time.sleep
        self.approval_policy = (
            approval_policy if approval_policy is not None else ApprovalPolicyConfig()
        )
        self._extra_bot_identities: tuple[str, ...] = tuple(bot_identities)
        self.ignored_pending_status_contexts: frozenset[str] = normalize_ignored_pending_contexts(
            ignored_pending_status_contexts
        )

    def _effective_bot_identities(self) -> tuple[str, ...]:
        names: list[str] = list(self._extra_bot_identities)
        if self.host_auth and self.host_auth.bot_name:
            names.append(self.host_auth.bot_name)
        return tuple(names)

    def _env(self) -> Mapping[str, str]:
        return os.environ if self._env_override is None else self._env_override

    def _known_secrets(self) -> tuple[str, ...]:
        secrets: list[str] = []
        if self.host_auth is not None:
            env = self._env()
            bot_tok = self.host_auth.resolve_bot_token(env)
            if bot_tok:
                secrets.append(bot_tok)
            human_tok = self.host_auth.resolve_human_token(env)
            if human_tok:
                secrets.append(human_tok)
        return tuple(secrets)

    def _scrub(self, text: str) -> str:
        return scrub_secrets(text, self._known_secrets())

    def _resolve_bot_token(self) -> str | None:
        if self.host_auth is None:
            return None
        return self.host_auth.resolve_bot_token(self._env())

    def _require_bot_token(self) -> str:
        token = self._resolve_bot_token()
        if not token:
            source = self.host_auth.token_source_status(self._env())[1] if self.host_auth else ""
            hint = f" ({source})" if source else ""
            raise GitHostError(
                f"GitLab Bot token is not available{hint}; configure `host_auth.token_env` "
                "or `host_auth.token_file`."
            )
        return token

    def _require_human_token(self) -> str:
        if self.host_auth is None or not self.host_auth.human_token_env:
            raise GitHostError(
                "GitLab human approval requires a dedicated `host_auth.human_token_env` "
                "(Bot token cannot approve Bot-authored Merge Requests)."
            )
        human_token = self.host_auth.resolve_human_token(self._env())
        if not human_token:
            raise GitHostError(
                f"GitLab human approval token environment variable "
                f"`{self.host_auth.human_token_env}` is unset or empty."
            )
        bot_token = self._resolve_bot_token()
        if bot_token and human_token == bot_token:
            raise GitHostError("GitLab human approval token must be distinct from the Bot token.")
        return human_token

    def _effective_remote_url(self) -> str | None:
        if self.repo_url:
            return self.repo_url
        return detect_git_origin_url(self.repo_root)

    def _resolve_target(self) -> tuple[str, str, str]:
        """Return `(api_base_v4, web_base, project_path)` for GitLab REST API v4."""
        remote = self._effective_remote_url()
        configured_api_base = (
            _normalize_gitlab_api_base(self.host_auth.api_base_url)
            if self.host_auth and self.host_auth.api_base_url
            else None
        )
        base_subpath = ""
        if configured_api_base:
            configured_web_base = configured_api_base.removesuffix("/api/v4")
            base_subpath = urllib.parse.urlparse(configured_web_base).path.strip("/")

        parsed_web_base, parsed_path = (
            _parse_gitlab_remote(remote, base_subpath=base_subpath) if remote else (None, None)
        )

        if configured_api_base:
            api_base = configured_api_base
        elif parsed_web_base:
            api_base = _normalize_gitlab_api_base(parsed_web_base)
        else:
            api_base = "https://gitlab.com/api/v4"

        web_base = api_base.removesuffix("/api/v4")

        project_path: str | None = None
        if self.host_auth is not None:
            ns = self.host_auth.namespace
            key = self.host_auth.project_key
            slug = self.host_auth.repo_slug
            if ns and slug:
                project_path = f"{ns.strip('/')}/{slug.strip('/')}"
            elif key and slug:
                project_path = f"{key.strip('/')}/{slug.strip('/')}"
            elif key and ("/" in key or key.isdigit()):
                project_path = key.strip("/")
            elif slug and "/" in slug:
                project_path = slug.strip("/")
        if not project_path:
            project_path = parsed_path

        if not project_path:
            raise GitHostError(
                "Unable to determine GitLab project path; configure `host_auth.namespace` + "
                "`host_auth.repo_slug` or `repo_url`."
            )
        return api_base, web_base, project_path

    def _project_endpoint(self, suffix: str) -> str:
        api_base, _web_base, project_path = self._resolve_target()
        encoded_project = urllib.parse.quote(project_path, safe="")
        clean_suffix = suffix.lstrip("/")
        return f"{api_base}/projects/{encoded_project}/{clean_suffix}"

    def _canonical_mr_url(self, mr_data: Mapping[str, Any], iid: int) -> str:
        raw_url = str(mr_data.get("web_url") or "").strip()
        if raw_url and "/api/v4/" not in raw_url:
            return raw_url
        _api_base, web_base, project_path = self._resolve_target()
        return f"{web_base}/{project_path}/-/merge_requests/{iid}"

    def _api_request(
        self,
        method: str,
        suffix: str,
        *,
        payload: dict[str, Any] | None = None,
        use_human_token: bool = False,
        accept: str = "application/json",
        max_bytes: int | None = None,
    ) -> HttpResponse:
        token = self._require_human_token() if use_human_token else self._require_bot_token()
        url = self._project_endpoint(suffix)
        headers: dict[str, str] = {
            "PRIVATE-TOKEN": token,
            "Accept": accept,
            "User-Agent": (
                self.host_auth.bot_name
                if self.host_auth and self.host_auth.bot_name
                else "forgecruise-gitlab"
            ),
        }
        body: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            return execute_http_with_retry(
                self._http_fn,
                method,
                url,
                headers,
                body,
                self.timeout_sec,
                max_attempts=self.http_retry_attempts,
                base_delay_sec=self.http_retry_base_delay_sec,
                sleep_fn=self._sleep_fn,
                max_bytes=max_bytes,
            )
        except GitHostError as exc:
            raise GitHostError(self._scrub(str(exc))) from exc
        except Exception as exc:
            raise GitHostError(self._scrub(f"GitLab API {method} failed: {exc}")) from exc

    def _api_json(
        self,
        method: str,
        suffix: str,
        *,
        payload: dict[str, Any] | None = None,
        use_human_token: bool = False,
        allow_404: bool = False,
    ) -> Any:
        resp = self._api_request(
            method,
            suffix,
            payload=payload,
            use_human_token=use_human_token,
        )
        if allow_404 and resp.status == 404:
            return None
        if not (200 <= resp.status < 300):
            detail = self._scrub(resp.text.strip() or f"HTTP {resp.status}")
            raise GitHostError(
                f"GitLab API {method} {suffix.split('?', 1)[0]} failed (HTTP {resp.status}): "
                f"{detail}"
            )
        if not resp.body:
            return {}
        try:
            return resp.json()
        except json.JSONDecodeError as exc:
            raise GitHostError(
                self._scrub(f"Invalid JSON from GitLab API ({method} {suffix}): {exc}")
            ) from exc

    def _exec_git(
        self,
        args: list[str],
        *,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        bot_token = self._resolve_bot_token()
        remote_url = self._effective_remote_url()
        use_askpass = bool(bot_token) and not is_non_http_remote(remote_url)
        strip_keys: tuple[str, ...] = (
            (self.host_auth.human_token_env,)
            if self.host_auth and self.host_auth.human_token_env
            else ()
        )
        askpass_creds = ("oauth2", bot_token) if (use_askpass and bot_token is not None) else None
        return run_host_git(
            self.repo_root,
            args,
            git_bin=self.git_bin,
            runner_fn=self._runner_fn,
            base_env=self._env(),
            strip_env_keys=strip_keys,
            askpass_creds=askpass_creds,
            allow_ssh=not use_askpass,
            secrets=self._known_secrets(),
            timeout_sec=self.git_timeout_sec,
            check=check,
        )

    def _fetch_commit_statuses(
        self, head_sha: str
    ) -> tuple[list[dict[str, Any]] | None, str | None]:
        """Paginate commit statuses fail-closed; return `(statuses, error_summary)`."""
        if not head_sha:
            return None, None
        enc_sha = urllib.parse.quote(head_sha, safe="")
        per_page = 100
        collected: list[dict[str, Any]] = []
        page = 1

        for _ in range(_MAX_PAGES):
            suffix = (
                f"repository/commits/{enc_sha}/statuses?per_page={per_page}"
                if page == 1
                else f"repository/commits/{enc_sha}/statuses?per_page={per_page}&page={page}"
            )
            resp = self._api_request("GET", suffix)
            if not (200 <= resp.status < 300):
                return None, f"commit statuses unavailable (HTTP {resp.status})"
            if not resp.body:
                return None, "commit statuses unavailable (empty page)"
            try:
                parsed = resp.json()
            except json.JSONDecodeError:
                return None, "commit statuses unavailable (invalid JSON)"
            if not isinstance(parsed, list):
                return None, "commit statuses unavailable (unexpected response)"

            collected.extend(item for item in parsed if isinstance(item, dict))
            next_page = _extract_next_page(resp.headers)
            if next_page is not None:
                if next_page <= page:
                    return None, "commit statuses unavailable (pagination cycle)"
                page = next_page
            elif any(k.lower() == "x-next-page" and v.strip() for k, v in resp.headers.items()):
                return None, "commit statuses unavailable (invalid next page)"
            elif len(parsed) >= per_page:
                page += 1
            else:
                break

        else:
            return None, "commit statuses unavailable (pagination limit)"
        return collected, None

    def _approval_notes(self, iid: int) -> Iterable[tuple[Any, Any]]:
        for page in range(1, _MAX_PAGES + 1):
            notes = self._api_json("GET", f"merge_requests/{iid}/notes?per_page=100&page={page}")
            if not isinstance(notes, list):
                return
            for note in notes:
                if (
                    isinstance(note, Mapping)
                    and note.get("system") is True
                    and note.get("body") == "approved this merge request"
                ):
                    yield note.get("author"), note.get("created_at")
            if len(notes) < 100:
                return

    def _hydrate_mr(self, mr_data: Mapping[str, Any]) -> PullRequestInfo:
        iid = int(mr_data["iid"])
        branch_name = str(mr_data.get("source_branch") or "")
        target_branch = str(mr_data.get("target_branch") or "")
        diff_refs = mr_data.get("diff_refs")
        head_sha = str(
            mr_data.get("sha")
            or (diff_refs.get("head_sha") if isinstance(diff_refs, Mapping) else "")
            or ""
        )
        state = _map_gitlab_state(mr_data.get("state"))

        approvals_resp = self._api_request("GET", f"merge_requests/{iid}/approvals")
        approvals_data: Mapping[str, Any] | None = None
        if 200 <= approvals_resp.status < 300 and approvals_resp.body:
            try:
                parsed = approvals_resp.json()
                if isinstance(parsed, Mapping):
                    approvals_data = parsed
            except json.JSONDecodeError:
                approvals_data = None
        approved = _is_gitlab_mr_approved(
            approvals_data,
            mr_data,
            approval_policy=self.approval_policy,
            bot_identities=self._effective_bot_identities(),
        )

        head_pipeline = mr_data.get("head_pipeline")
        pipeline_map = head_pipeline if isinstance(head_pipeline, Mapping) else None

        commit_statuses, status_error = self._fetch_commit_statuses(head_sha)
        checks_status, checks_summary = _rollup_gitlab_checks(
            pipeline_map,
            commit_statuses,
            status_error=status_error,
            ignored_pending_status_contexts=self.ignored_pending_status_contexts,
        )
        merge_sha: str | None = None
        if state == PullRequestState.MERGED:
            for key in ("merge_commit_sha", "squash_commit_sha"):
                val = mr_data.get(key)
                if isinstance(val, str) and val.strip():
                    merge_sha = val.strip()
                    break

        return PullRequestInfo(
            number=iid,
            url=self._canonical_mr_url(mr_data, iid),
            branch_name=branch_name,
            target_branch=target_branch,
            head_sha=head_sha,
            merge_sha=merge_sha,
            state=state,
            approved=approved,
            approval_time_floor=approval_time_floor(
                mr_data.get("created_at"),
                qualifying_approval_dates(
                    (
                        item
                        for item in approvals_data["approved_by"]
                        if isinstance(item, Mapping)
                        and _is_gitlab_mr_approved(
                            {"approved_by": [item]},
                            mr_data,
                            approval_policy=self.approval_policy,
                            bot_identities=self._effective_bot_identities(),
                        )
                    ),
                    date_key="approved_at",
                    history=lambda: self._approval_notes(iid),
                )
                if approved and approvals_data
                else (),
            ),
            checks_status=checks_status,
            checks_summary=checks_summary,
            mergeable=_is_gitlab_mr_mergeable(mr_data),
        )

    def ensure_branch(self, *, branch_name: str, base_branch: str) -> str:
        """Atomically ensure remote `branch_name` exists from `base_branch` (race-safe)."""
        return ensure_remote_branch(
            repo_root=self.repo_root,
            branch_name=branch_name,
            base_branch=base_branch,
            push_branch=self.push_branch,
            repo_locks=self.repo_locks,
            run_git=self._exec_git,
            secrets=self._known_secrets(),
        )

    def get_pull_request(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> PullRequestInfo | None:
        """Fetch Merge Request state, approvals, pipeline/commit checks, and conflict status."""
        if pr_number is not None:
            mr_data = self._api_json("GET", f"merge_requests/{pr_number}", allow_404=True)
            if not isinstance(mr_data, Mapping):
                return None
            return self._hydrate_mr(mr_data)

        encoded_branch = urllib.parse.quote(branch_name, safe="")
        listing = self._api_json(
            "GET",
            f"merge_requests?source_branch={encoded_branch}&state=all"
            "&order_by=updated_at&sort=desc&per_page=20",
        )
        if not isinstance(listing, list) or not listing:
            return None

        chosen: Mapping[str, Any] | None = None
        for item in listing:
            if isinstance(item, Mapping) and str(item.get("state") or "").lower() == "opened":
                chosen = item
                break
        if chosen is None:
            for item in listing:
                if isinstance(item, Mapping):
                    chosen = item
                    break
        if chosen is None:
            return None

        # Fetch full MR detail when list payload omits head_pipeline or conflict flags
        if ("head_pipeline" not in chosen or "has_conflicts" not in chosen) and chosen.get(
            "iid"
        ) is not None:
            detail = self._api_json("GET", f"merge_requests/{int(chosen['iid'])}", allow_404=True)
            if isinstance(detail, Mapping):
                chosen = detail
        return self._hydrate_mr(chosen)

    def list_open_pull_requests(self, branch_prefix: str = "fc/") -> list[PullRequestInfo]:
        """List all open GitLab Merge Requests whose source branch starts with `branch_prefix`."""
        per_page = 100
        page = 1
        raw_items: list[Mapping[str, Any]] = []
        seen_iids: set[int] = set()

        for _ in range(_MAX_PAGES):
            suffix = (
                f"merge_requests?state=opened&per_page={per_page}"
                if page == 1
                else f"merge_requests?state=opened&per_page={per_page}&page={page}"
            )
            resp = self._api_request("GET", suffix)
            if not (200 <= resp.status < 300):
                detail = self._scrub(resp.text.strip() or f"HTTP {resp.status}")
                raise GitHostError(
                    f"GitLab API GET merge_requests failed (HTTP {resp.status}): {detail}"
                )
            try:
                listing = resp.json() if resp.body else []
            except json.JSONDecodeError as exc:
                raise GitHostError(
                    self._scrub(f"Invalid JSON from GitLab merge_requests: {exc}")
                ) from exc
            if not isinstance(listing, list):
                raise GitHostError("Expected JSON array from GitLab merge_requests endpoint")

            for item in listing:
                if not isinstance(item, Mapping):
                    continue
                raw_iid = item.get("iid")
                if raw_iid is not None:
                    iid_int = int(raw_iid)
                    if iid_int in seen_iids:
                        continue
                    seen_iids.add(iid_int)
                raw_items.append(item)

            next_page = _extract_next_page(resp.headers)
            if next_page is not None:
                if next_page <= page:
                    raise GitHostError("Invalid GitLab MR pagination")
                page = next_page
            elif len(listing) >= per_page:
                page += 1
            else:
                break
        else:
            raise GitHostError("GitLab MR pagination limit")

        results: list[PullRequestInfo] = []
        for item in raw_items:
            source_branch = str(item.get("source_branch") or "")
            if branch_prefix and not source_branch.startswith(branch_prefix):
                continue
            hydrated_src: Mapping[str, Any] = item
            if ("head_pipeline" not in item or "has_conflicts" not in item) and item.get(
                "iid"
            ) is not None:
                detail = self._api_json("GET", f"merge_requests/{int(item['iid'])}", allow_404=True)
                if isinstance(detail, Mapping):
                    hydrated_src = detail
            pr = self._hydrate_mr(hydrated_src)
            if pr.state == PullRequestState.OPEN:
                results.append(pr)
        results.sort(key=lambda item: item.number)
        return results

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
        """Push `branch_name` (honoring `force_push`) and create or update the GitLab MR."""
        push_remote_branch(
            branch_name=branch_name,
            head_sha=head_sha,
            force_push=force_push,
            push_branch=self.push_branch and refresh_number is None,
            repo_locks=self.repo_locks,
            run_git=self._exec_git,
        )

        title = f"{spec.id}: {spec.title}"
        remove_source_branch = not spec.is_promotion
        existing = self.get_pull_request(branch_name=branch_name)
        if refresh_number is not None:
            check_refresh_target(existing, refresh_number, branch_name, target_branch, head_sha)
        if existing is not None and existing.state == PullRequestState.OPEN:
            updated = self._api_json(
                "PUT",
                f"merge_requests/{existing.number}",
                payload={
                    "title": title,
                    "description": body,
                    "target_branch": target_branch,
                    "remove_source_branch": remove_source_branch,
                },
            )
            if isinstance(updated, Mapping) and "iid" in updated:
                return self._hydrate_mr(updated)
            refreshed = self.get_pull_request(branch_name=branch_name, pr_number=existing.number)
            if refreshed is None:
                raise GitHostError(f"GitLab MR !{existing.number} disappeared after update")
            return refreshed

        create_resp = self._api_request(
            "POST",
            "merge_requests",
            payload={
                "source_branch": branch_name,
                "target_branch": target_branch,
                "title": title,
                "description": body,
                "remove_source_branch": remove_source_branch,
            },
        )
        if create_resp.status == 409:
            race_existing = self.get_pull_request(branch_name=branch_name)
            if race_existing is not None and race_existing.state == PullRequestState.OPEN:
                self._api_json(
                    "PUT",
                    f"merge_requests/{race_existing.number}",
                    payload={
                        "title": title,
                        "description": body,
                        "target_branch": target_branch,
                        "remove_source_branch": remove_source_branch,
                    },
                )
                refreshed = self.get_pull_request(
                    branch_name=branch_name, pr_number=race_existing.number
                )
                if refreshed is not None:
                    return refreshed

        if not (200 <= create_resp.status < 300):
            detail = self._scrub(create_resp.text.strip() or f"HTTP {create_resp.status}")
            raise GitHostError(f"GitLab MR creation failed (HTTP {create_resp.status}): {detail}")
        try:
            created_data = create_resp.json()
        except json.JSONDecodeError as exc:
            raise GitHostError(self._scrub(f"Invalid JSON from GitLab MR create: {exc}")) from exc

        if isinstance(created_data, Mapping) and "iid" in created_data:
            return self._hydrate_mr(created_data)
        fetched = self.get_pull_request(branch_name=branch_name)
        if fetched is None:
            raise GitHostError(f"GitLab MR for branch {branch_name!r} not visible after creation")
        return fetched

    def get_failed_checks_log(
        self, *, pr_number: int, head_sha: str, max_bytes: int = 12288
    ) -> str:
        """Fetch bounded UTF-8 failed GitLab pipeline/job diagnostics (fail-safe `""`)."""
        if max_bytes <= 0:
            return ""
        try:
            mr_data = self._api_json("GET", f"merge_requests/{pr_number}", allow_404=True)
            if not isinstance(mr_data, Mapping):
                return ""

            mr_sha = str(mr_data.get("sha") or "").strip()
            wanted_sha = head_sha.strip()
            if wanted_sha and mr_sha and not _shas_match(mr_sha, wanted_sha):
                return ""
            effective_sha = wanted_sha or mr_sha

            secrets = self._known_secrets()
            sections: list[str] = []

            pipeline_id: int | None = None
            head_pipeline = mr_data.get("head_pipeline")
            if isinstance(head_pipeline, Mapping):
                p_status = str(head_pipeline.get("status") or "").strip().lower()
                p_sha = str(head_pipeline.get("sha") or "").strip()
                if (
                    p_status in _GITLAB_FAILED_STATUSES
                    and head_pipeline.get("id") is not None
                    and (not effective_sha or not p_sha or _shas_match(p_sha, effective_sha))
                ):
                    pipeline_id = int(head_pipeline["id"])

            if pipeline_id is None:
                pipes_resp = self._api_request(
                    "GET", f"merge_requests/{pr_number}/pipelines?per_page=10"
                )
                if 200 <= pipes_resp.status < 300 and pipes_resp.body:
                    pipes = pipes_resp.json()
                    if isinstance(pipes, list):
                        for pipe in pipes:
                            if not isinstance(pipe, Mapping):
                                continue
                            p_status = str(pipe.get("status") or "").strip().lower()
                            p_sha = str(pipe.get("sha") or "").strip()
                            if (
                                p_status in _GITLAB_FAILED_STATUSES
                                and pipe.get("id") is not None
                                and (
                                    not effective_sha
                                    or not p_sha
                                    or _shas_match(p_sha, effective_sha)
                                )
                            ):
                                pipeline_id = int(pipe["id"])
                                break

            trace_cap_bytes = max(max_bytes * 8, 256 * 1024)
            fetched_jobs: list[tuple[str, str]] = []
            if pipeline_id is not None:
                jobs_resp = self._api_request(
                    "GET", f"pipelines/{pipeline_id}/jobs?scope[]=failed&per_page=20"
                )
                jobs_list: list[Any] = []
                if 200 <= jobs_resp.status < 300 and jobs_resp.body:
                    parsed_jobs = jobs_resp.json()
                    if isinstance(parsed_jobs, list):
                        jobs_list = parsed_jobs

                for job in jobs_list:
                    if len(fetched_jobs) >= 2:
                        break
                    if not isinstance(job, Mapping) or job.get("id") is None:
                        continue
                    job_id = int(job["id"])
                    job_name = str(job.get("name") or f"job-{job_id}")
                    trace_resp = self._api_request(
                        "GET",
                        f"jobs/{job_id}/trace",
                        accept="text/plain",
                        max_bytes=trace_cap_bytes,
                    )
                    if 200 <= trace_resp.status < 300 and trace_resp.text.strip():
                        fetched_jobs.append((f"{job_name} (#{job_id})", trace_resp.text))
                    else:
                        reason = str(job.get("failure_reason") or job.get("status") or "failed")
                        stage = str(job.get("stage") or "")
                        summary = f"stage={stage} reason={reason}".strip()
                        fetched_jobs.append((f"{job_name} (#{job_id})", summary))

            if fetched_jobs:
                sep = "\n\n"
                sep_bytes = len(sep.encode("utf-8")) * (len(fetched_jobs) - 1)
                available = max(0, max_bytes - sep_bytes)
                per_job_budget = available // len(fetched_jobs)
                for label, raw_trace in fetched_jobs:
                    header = f"[GitLab job {label} failed log]\n"
                    header_bytes = len(header.encode("utf-8"))
                    scrubbed_raw = self._scrub(raw_trace)
                    body_budget = per_job_budget - header_bytes
                    if body_budget <= 0:
                        excerpt = bound_ci_log(
                            scrubbed_raw, max_bytes=per_job_budget, extra_secrets=secrets
                        )
                        if excerpt:
                            sections.append(excerpt)
                    else:
                        excerpt = bound_ci_log(
                            scrubbed_raw, max_bytes=body_budget, extra_secrets=secrets
                        )
                        if excerpt:
                            sections.append(f"{header}{excerpt}")

            if not sections and effective_sha:
                commit_statuses, _err = self._fetch_commit_statuses(effective_sha)
                if commit_statuses:
                    lines: list[str] = []
                    for entry in commit_statuses:
                        status = str(entry.get("status") or "").strip().lower()
                        if status not in _GITLAB_FAILED_STATUSES:
                            continue
                        name = str(entry.get("name") or "status")
                        desc = str(entry.get("description") or "").strip()
                        target = str(entry.get("target_url") or "").strip()
                        detail = f"[GitLab commit status] {name} ({status})"
                        if desc:
                            detail += f": {desc}"
                        if target:
                            detail += f" ({target})"
                        lines.append(self._scrub(detail))
                    if lines:
                        sections.append(
                            bound_ci_log(
                                "\n".join(lines), max_bytes=max_bytes, extra_secrets=secrets
                            )
                        )

            if not sections:
                return ""
            return truncate_utf8(self._scrub("\n\n".join(sections)), max_bytes)
        except Exception:
            return ""

    def post_comment(self, *, pr_number: int, body: str) -> None:
        """Post a Merge Request note on GitLab MR `!pr_number` as Bot."""
        self._api_json(
            "POST",
            f"merge_requests/{pr_number}/notes",
            payload={"body": body},
        )

    def approve_pull_request(
        self, *, pr_number: int, approver: str = "engineer"
    ) -> PullRequestInfo:
        """Approve GitLab MR `!pr_number` strictly using the separate `human_token_env`."""
        _ = approver
        self._api_json(
            "POST",
            f"merge_requests/{pr_number}/approve",
            payload={},
            use_human_token=True,
        )
        refreshed = self.get_pull_request(branch_name="", pr_number=pr_number)
        if refreshed is None:
            raise GitHostError(f"GitLab MR !{pr_number} not found after human approval")
        return refreshed

    def _wait_for_rebase(self, pr_number: int, initial_resp: Any) -> None:
        if not isinstance(initial_resp, Mapping):
            return
        initial_err = str(initial_resp.get("merge_error") or "").strip()
        if initial_err:
            raise GitHostError(f"GitLab MR !{pr_number} rebase failed: {self._scrub(initial_err)}")
        if initial_resp.get("rebase_in_progress") is not True:
            return

        timeout = max(0.0, float(self.rebase_timeout_sec))
        interval = max(0.0, float(self.rebase_poll_interval_sec))
        start = time.monotonic()
        waited = 0.0

        while True:
            remaining = timeout - max(time.monotonic() - start, waited)
            if remaining <= 0:
                raise GitHostError(
                    f"Timed out waiting for GitLab MR !{pr_number} rebase to complete "
                    f"after {timeout:g}s"
                )
            sleep_for = min(interval, remaining) if interval > 0 else 0.0
            if sleep_for > 0:
                self._sleep_fn(sleep_for)
                waited += sleep_for
            else:
                waited = timeout

            mr_data = self._api_json(
                "GET",
                f"merge_requests/{pr_number}?include_rebase_in_progress=true",
            )
            if isinstance(mr_data, Mapping):
                merge_error = str(mr_data.get("merge_error") or "").strip()
                if merge_error:
                    raise GitHostError(
                        f"GitLab MR !{pr_number} rebase failed: {self._scrub(merge_error)}"
                    )
                if mr_data.get("rebase_in_progress") is not True:
                    if mr_data.get("has_conflicts") is True:
                        raise GitHostError(
                            f"GitLab MR !{pr_number} rebase finished with merge conflicts"
                        )
                    return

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
        """Merge GitLab MR `!pr_number` (`squash`/`merge`/`rebase`) and refresh target ref."""
        if merge_strategy not in {MergeStrategy.SQUASH, MergeStrategy.MERGE, MergeStrategy.REBASE}:
            raise GitHostError(
                f"MergeStrategy.{merge_strategy.name} ({merge_strategy.value!r}) is not supported "
                "by GitLab; use 'squash', 'merge', or 'rebase'."
            )
        with self.repo_locks.merge_branch(target_branch):
            if expected_head_sha is not None:
                current = self._api_json("GET", f"merge_requests/{pr_number}")
                if (
                    not isinstance(current, Mapping)
                    or current.get("sha") != expected_head_sha
                    or current.get("target_branch") != target_branch
                ):
                    raise GitHostError(f"GitLab MR !{pr_number} target or head SHA changed")
            if merge_strategy == MergeStrategy.REBASE:
                rebase_resp = self._api_json(
                    "PUT", f"merge_requests/{pr_number}/rebase", payload={}
                )
                self._wait_for_rebase(pr_number, rebase_resp)
                if expected_head_sha is not None:
                    refreshed = self._api_json("GET", f"merge_requests/{pr_number}")
                    if (
                        not isinstance(refreshed, Mapping)
                        or refreshed.get("sha") != expected_head_sha
                        or refreshed.get("target_branch") != target_branch
                    ):
                        raise GitHostError(
                            "GitLab rebase changed the head, review and verify the new SHA"
                        )
                merge_payload: dict[str, Any] = {
                    "squash": False,
                    "should_remove_source_branch": delete_source_branch,
                }
            elif merge_strategy == MergeStrategy.MERGE:
                merge_payload = {
                    "squash": False,
                    "should_remove_source_branch": delete_source_branch,
                    "merge_commit_message": commit_title,
                }
            else:
                merge_payload = {
                    "squash": True,
                    "should_remove_source_branch": delete_source_branch,
                    "squash_commit_message": commit_title,
                }

            if expected_head_sha is not None:
                merge_payload["sha"] = expected_head_sha
            merged = self._api_json(
                "PUT",
                f"merge_requests/{pr_number}/merge",
                payload=merge_payload,
            )

            if self.push_branch and target_branch:
                with contextlib.suppress(GitHostError), self.repo_locks.git_admin():
                    self._exec_git(["fetch", "origin", target_branch], check=False)

            if isinstance(merged, Mapping) and merged.get("state") == "merged":
                for key in ("merge_commit_sha", "squash_commit_sha"):
                    val = merged.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
            raise GitHostError(f"GitLab MR !{pr_number} merge unconfirmed")

    def set_commit_status(
        self,
        sha: str,
        state: str,
        context: str,
        description: str = "",
        target_url: str | None = None,
    ) -> None:
        """Publish a GitLab commit status via `/projects/<id>/statuses/<sha>`."""
        clean_sha = validate_commit_sha(sha)
        clean_context = context.strip()
        if not clean_context:
            raise GitHostError("Commit status context cannot be empty")

        state_map = {
            "success": "success",
            "passed": "success",
            "pass": "success",
            "failure": "failed",
            "failed": "failed",
            "fail": "failed",
            "error": "failed",
            "pending": "pending",
            "running": "running",
            "canceled": "canceled",
            "cancelled": "canceled",
        }
        gl_state = state_map.get(state.strip().lower())
        if gl_state is None:
            raise GitHostError(
                f"Unsupported GitLab commit status state {state!r}; "
                "expected pending, running, success, failure, error, or canceled"
            )

        payload: dict[str, Any] = {
            "state": gl_state,
            "name": clean_context,
        }
        if description:
            payload["description"] = description[:255]
        if target_url:
            payload["target_url"] = target_url

        self._api_json(
            "POST",
            f"statuses/{urllib.parse.quote(clean_sha, safe='')}",
            payload=payload,
        )
