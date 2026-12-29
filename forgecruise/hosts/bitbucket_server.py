"""Pure-stdlib `BitbucketServerAdapter` for Bitbucket Server / Data Center REST API 1.0."""

from __future__ import annotations

import base64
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
    GitHostError,
    HttpRequestFn,
    HttpResponse,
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
from forgecruise.models import (
    CheckStatus,
    MergeStrategy,
    PullRequestInfo,
    PullRequestState,
    SpecContract,
)
from forgecruise.workspace import GitRepoLocks

_BB_FAILED_STATES = frozenset({"FAILED", "STOPPED"})
_BB_PASSED_STATES = frozenset({"SUCCESSFUL"})
_MAX_PAGES = 50


def format_bitbucket_auth_header(token: str) -> str:
    """Format a Bitbucket HTTP `Authorization` header (`Basic` for `user:pass`, else `Bearer`)."""
    if ":" in token:
        encoded = base64.b64encode(token.encode("utf-8")).decode("ascii")
        return f"Basic {encoded}"
    return f"Bearer {token}"


def git_credentials_from_token(token: str) -> tuple[str, str]:
    """Derive `(username, password)` credentials for `GIT_ASKPASS` from a Bitbucket token."""
    if ":" in token:
        user, password = token.split(":", 1)
        return user or "x-token-auth", password
    return "x-token-auth", token


def parse_bitbucket_remote(
    remote_url: str, *, base_subpath: str = ""
) -> tuple[str | None, str | None, str | None]:
    """Extract `(base_url, project_or_workspace, repo_slug)` preserving reverse-proxy subpaths."""
    cleaned = remote_url.strip()
    if not cleaned:
        return None, None, None

    origin_url: str | None = None
    path_part = ""

    scp_match = re.match(r"^(?:[^@/\s]+@)?([^:/\s]+):(.+)$", cleaned)
    if scp_match and "://" not in cleaned:
        host = scp_match.group(1)
        origin_url = f"https://{host}"
        path_part = scp_match.group(2)
    else:
        parsed = urllib.parse.urlparse(cleaned)
        if parsed.scheme in {"http", "https", "ssh"} and parsed.hostname:
            scheme = parsed.scheme if parsed.scheme in {"http", "https"} else "https"
            netloc = parsed.hostname
            if parsed.scheme in {"http", "https"} and parsed.port:
                netloc = f"{parsed.hostname}:{parsed.port}"
            origin_url = f"{scheme}://{netloc}"
            path_part = parsed.path

    norm_path = path_part.strip("/").removesuffix(".git")
    segments = [seg for seg in norm_path.split("/") if seg]
    norm_subpath_segs = [seg for seg in base_subpath.strip("/").split("/") if seg]

    # Bitbucket Server HTTP clone URLs: `[<subpath>/]scm/<PROJECT>/<slug>.git`
    for idx, seg in enumerate(segments):
        if seg.lower() == "scm" and idx + 2 < len(segments):
            prefix = segments[:idx]
            full_base = (
                f"{origin_url}/{'/'.join(prefix)}" if (origin_url and prefix) else origin_url
            )
            return full_base, segments[idx + 1], segments[idx + 2]

    # Bitbucket Server web URLs: `[<subpath>/]projects/<PROJECT>/repos/<slug>`
    for idx, seg in enumerate(segments):
        if (
            seg.lower() == "projects"
            and idx + 3 < len(segments)
            and segments[idx + 2].lower() == "repos"
        ):
            prefix = segments[:idx]
            full_base = (
                f"{origin_url}/{'/'.join(prefix)}" if (origin_url and prefix) else origin_url
            )
            return full_base, segments[idx + 1], segments[idx + 3]

    if norm_subpath_segs and segments[: len(norm_subpath_segs)] == norm_subpath_segs:
        rest = segments[len(norm_subpath_segs) :]
        full_base = f"{origin_url}/{'/'.join(norm_subpath_segs)}" if origin_url else None
        if len(rest) >= 2:
            return full_base, rest[-2], rest[-1]
        return full_base, None, None

    if len(segments) >= 2:
        prefix = segments[:-2]
        full_base = f"{origin_url}/{'/'.join(prefix)}" if (origin_url and prefix) else origin_url
        return full_base, segments[-2], segments[-1]
    return origin_url, None, None


def rollup_bitbucket_build_statuses(
    values: list[dict[str, Any]] | None,
    *,
    status_error: str | None = None,
    ignored_pending_status_contexts: Iterable[str] = (),
) -> tuple[CheckStatus, str]:
    """Fail-closed rollup of Bitbucket commit build statuses."""
    ignored_contexts = normalize_ignored_pending_contexts(ignored_pending_status_contexts)
    failed_names: list[str] = []
    pending_names: list[str] = []
    counted = 0

    if status_error:
        counted += 1
        pending_names.append(status_error)

    if values:
        for item in values:
            if not isinstance(item, dict):
                continue
            state = str(item.get("state") or "").strip().upper()
            if not state:
                continue
            raw_key = item.get("key")
            exact_key = raw_key.strip() if isinstance(raw_key, str) else ""
            if state == "INPROGRESS" and exact_key and exact_key in ignored_contexts:
                continue
            counted += 1
            name = str(item.get("name") or item.get("key") or "build").strip() or "build"
            if state in _BB_FAILED_STATES:
                failed_names.append(name)
            elif state not in _BB_PASSED_STATES:
                # Fail-closed: INPROGRESS and unknown states block merge as PENDING
                pending_names.append(name)

    if counted == 0:
        return CheckStatus.PASSED, "No status checks configured"
    if failed_names:
        return CheckStatus.FAILED, f"Failed builds: {', '.join(failed_names)}"
    if pending_names:
        return CheckStatus.PENDING, f"Pending builds: {', '.join(pending_names)}"
    return CheckStatus.PASSED, f"{counted} check(s) green"


def map_bitbucket_pr_state(raw_state: Any) -> PullRequestState:
    """Normalize Bitbucket Server/Cloud PR state into `PullRequestState`."""
    upper = str(raw_state or "OPEN").strip().upper()
    if upper == "MERGED":
        return PullRequestState.MERGED
    if upper in {"DECLINED", "SUPERSEDED", "CLOSED"}:
        return PullRequestState.CLOSED
    return PullRequestState.OPEN


def map_bitbucket_build_state(state: str) -> str:
    """Normalize platform-agnostic commit status state into Bitbucket build state."""
    state_map = {
        "success": "SUCCESSFUL",
        "successful": "SUCCESSFUL",
        "passed": "SUCCESSFUL",
        "pass": "SUCCESSFUL",
        "failure": "FAILED",
        "failed": "FAILED",
        "fail": "FAILED",
        "error": "FAILED",
        "stopped": "STOPPED",
        "pending": "INPROGRESS",
        "running": "INPROGRESS",
        "inprogress": "INPROGRESS",
    }
    mapped = state_map.get(state.strip().lower())
    if mapped is None:
        raise GitHostError(
            f"Unsupported Bitbucket build status state {state!r}; "
            "expected pending, success, failure, or error"
        )
    return mapped


def _normalize_server_base(raw_base: str) -> str:
    stripped = raw_base.strip().rstrip("/")
    for suffix in ("/rest/api/1.0", "/rest/api/latest"):
        if stripped.endswith(suffix):
            stripped = stripped[: -len(suffix)]
    return stripped


def _normalize_desired_reviewers(reviewers: Iterable[str] | None) -> list[str]:
    if not reviewers:
        return []
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in reviewers:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            normalized.append(cleaned)
    return normalized


def _reconcile_server_reviewers(
    existing_raw: Mapping[str, Any],
    desired_reviewers: Iterable[str] | None = None,
) -> list[dict[str, Any]] | None:
    """Union latest server reviewers with desired handles without copying verdict fields."""
    raw_existing = existing_raw.get("reviewers")
    has_existing_list = isinstance(raw_existing, list)
    reconciled: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    if isinstance(raw_existing, list):
        for entry in raw_existing:
            if not isinstance(entry, Mapping):
                continue
            user = entry.get("user")
            if not isinstance(user, Mapping):
                continue
            raw_name = user.get("name")
            raw_slug = user.get("slug")
            name = raw_name.strip() if isinstance(raw_name, str) else ""
            slug = raw_slug.strip() if isinstance(raw_slug, str) else ""
            keys = {k.lower() for k in (name, slug) if k}
            if not keys:
                continue
            if keys & seen_keys:
                seen_keys |= keys
                continue
            seen_keys |= keys
            # Strip `approved`/`status` fields so PUT never manufactures or restores verdicts
            reconciled.append({"user": {"name": name or slug}})

    for handle in _normalize_desired_reviewers(desired_reviewers):
        key = handle.lower()
        if key in seen_keys:
            continue
        seen_keys.add(key)
        reconciled.append({"user": {"name": handle}})

    if reconciled or has_existing_list:
        return reconciled
    return None


def _is_server_pr_approved(
    pr_data: Mapping[str, Any],
    *,
    approval_policy: ApprovalPolicyConfig | None = None,
    bot_identities: Iterable[str] = (),
) -> bool:
    from_ref = pr_data.get("fromRef")
    if not isinstance(from_ref, Mapping):
        return False
    raw_head_commit = from_ref.get("latestCommit")
    if not isinstance(raw_head_commit, str) or not raw_head_commit.strip():
        return False
    head_commit_lower = raw_head_commit.strip().lower()

    entries: list[Mapping[str, Any]] = []
    for list_key in ("reviewers", "participants"):
        raw = pr_data.get(list_key)
        if raw is None:
            continue
        if not isinstance(raw, list):
            return False
        for item in raw:
            if not isinstance(item, Mapping):
                return False
            entries.append(item)

    verdicts: list[NormalizedReviewerVerdict] = []
    for entry in entries:
        status = str(entry.get("status") or "").strip().upper()
        blocking_veto = status == "NEEDS_WORK"
        raw_reviewed_commit = entry.get("lastReviewedCommit")
        reviewed_commit_matches = (
            isinstance(raw_reviewed_commit, str)
            and bool(raw_reviewed_commit.strip())
            and raw_reviewed_commit.strip().lower() == head_commit_lower
        )
        is_approved = (
            (entry.get("approved") is True or status == "APPROVED")
            and not blocking_veto
            and reviewed_commit_matches
        )

        user = entry.get("user")
        actors_list: list[str] = []
        is_bot = False
        ambiguous = False
        if user is not None:
            if not isinstance(user, Mapping):
                ambiguous = True
            else:
                for key in ("name", "slug"):
                    raw_val = user.get(key)
                    if raw_val is None:
                        continue
                    if not isinstance(raw_val, str):
                        ambiguous = True
                        continue
                    cleaned = raw_val.strip()
                    if cleaned:
                        actors_list.append(cleaned)
                user_type = str(user.get("type") or "").strip().upper()
                if user_type == "SERVICE":
                    is_bot = True
                if any(a.lower().endswith("[bot]") for a in actors_list):
                    is_bot = True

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


class BitbucketBaseAdapter:
    """Shared auth, secret scrubbing, bounded HTTP retry, and locked Git base for Bitbucket."""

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

    def _format_http_error(self, message: str) -> str:
        return self._scrub(message)

    def _env(self) -> Mapping[str, str]:
        return os.environ if self._env_override is None else self._env_override

    def _known_secrets(self) -> tuple[str, ...]:
        secrets: list[str] = []
        if self.host_auth is not None:
            env = self._env()
            for tok in (
                self.host_auth.resolve_bot_token(env),
                self.host_auth.resolve_human_token(env),
            ):
                if not tok:
                    continue
                secrets.append(tok)
                if ":" in tok:
                    encoded = base64.b64encode(tok.encode("utf-8")).decode("ascii")
                    secrets.append(encoded)
                    _user, password = tok.split(":", 1)
                    if password:
                        secrets.append(password)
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
                f"Bitbucket Bot token is not available{hint}; configure `host_auth.token_env` "
                "or `host_auth.token_file`."
            )
        return token

    def _require_human_token(self) -> str:
        if self.host_auth is None or not self.host_auth.human_token_env:
            raise GitHostError(
                "Bitbucket human approval requires a dedicated `host_auth.human_token_env` "
                "(Bot token cannot approve Bot-authored Pull Requests)."
            )
        human_token = self.host_auth.resolve_human_token(self._env())
        if not human_token:
            raise GitHostError(
                f"Bitbucket human approval token environment variable "
                f"`{self.host_auth.human_token_env}` is unset or empty."
            )
        bot_token = self._resolve_bot_token()
        if bot_token and human_token == bot_token:
            raise GitHostError(
                "Bitbucket human approval token must be distinct from the Bot token."
            )
        return human_token

    def _effective_remote_url(self) -> str | None:
        if self.repo_url:
            return self.repo_url
        return detect_git_origin_url(self.repo_root)

    def _api_request(
        self,
        method: str,
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        use_human_token: bool = False,
        max_bytes: int | None = None,
    ) -> HttpResponse:
        token = self._require_human_token() if use_human_token else self._require_bot_token()
        headers: dict[str, str] = {
            "Authorization": format_bitbucket_auth_header(token),
            "Accept": "application/json",
            "User-Agent": (
                self.host_auth.bot_name
                if self.host_auth and self.host_auth.bot_name
                else "forgecruise-bitbucket"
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
            raise GitHostError(self._format_http_error(str(exc))) from exc
        except Exception as exc:
            raise GitHostError(
                self._format_http_error(f"Bitbucket API {method} failed: {exc}")
            ) from exc

    def _api_json(
        self,
        method: str,
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        use_human_token: bool = False,
        allow_404: bool = False,
    ) -> Any:
        resp = self._api_request(method, url, payload=payload, use_human_token=use_human_token)
        if allow_404 and resp.status == 404:
            return None
        if not (200 <= resp.status < 300):
            detail = self._scrub(resp.text.strip() or f"HTTP {resp.status}")
            raise GitHostError(
                self._format_http_error(
                    f"Bitbucket API {method} failed (HTTP {resp.status}): {detail}"
                )
            )
        if not resp.body:
            return {}
        try:
            return resp.json()
        except json.JSONDecodeError as exc:
            raise GitHostError(
                self._scrub(f"Invalid JSON from Bitbucket API ({method}): {exc}")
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
        askpass_creds = (
            git_credentials_from_token(bot_token)
            if (use_askpass and bot_token is not None)
            else None
        )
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


class BitbucketServerAdapter(BitbucketBaseAdapter):
    """`GitHostAdapter` for Bitbucket Server / Data Center (REST API 1.0)."""

    def _needs_ssh_api_base_url_hint(self) -> bool:
        if self.host_auth and self.host_auth.api_base_url:
            return False
        remote = (self._effective_remote_url() or "").strip().lower()
        return remote.startswith("ssh://")

    def _format_http_error(self, message: str) -> str:
        scrubbed = self._scrub(message)
        if self._needs_ssh_api_base_url_hint() and "host_auth.api_base_url" not in scrubbed:
            return (
                f"{scrubbed}. Hint: remote uses ssh:// without explicit "
                "`host_auth.api_base_url`; configure `host_auth.api_base_url` "
                "(e.g. https://<host> or http://<host>:<port>/<context>) for "
                "Bitbucket Server REST API requests."
            )
        return scrubbed

    def _resolve_target(self) -> tuple[str, str, str]:
        remote = self._effective_remote_url()
        configured_base = (
            _normalize_server_base(self.host_auth.api_base_url)
            if self.host_auth and self.host_auth.api_base_url
            else None
        )
        base_subpath = (
            urllib.parse.urlparse(configured_base).path.strip("/") if configured_base else ""
        )
        parsed_base, parsed_proj, parsed_slug = (
            parse_bitbucket_remote(remote, base_subpath=base_subpath)
            if remote
            else (None, None, None)
        )
        raw_base = configured_base or parsed_base
        if not raw_base:
            raise GitHostError(
                "Bitbucket Server requires `host_auth.api_base_url` or a configured `repo_url`."
            )
        base_url = _normalize_server_base(raw_base)
        project_key = (
            (self.host_auth.project_key if self.host_auth else None)
            or (self.host_auth.namespace if self.host_auth else None)
            or parsed_proj
        )
        repo_slug = (self.host_auth.repo_slug if self.host_auth else None) or parsed_slug
        if not project_key or not repo_slug:
            raise GitHostError(
                "Bitbucket Server requires `host_auth.project_key` and `host_auth.repo_slug` "
                "(or a parseable `repo_url`)."
            )
        return base_url, project_key, repo_slug

    def _repo_prefix(self) -> tuple[str, str, str, str]:
        base_url, project_key, repo_slug = self._resolve_target()
        enc_proj = urllib.parse.quote(project_key, safe="")
        enc_slug = urllib.parse.quote(repo_slug, safe="")
        repo_api = f"{base_url}/rest/api/1.0/projects/{enc_proj}/repos/{enc_slug}"
        return base_url, project_key, repo_slug, repo_api

    def _canonical_pr_url(
        self, pr_data: Mapping[str, Any], pr_id: int, base_url: str, proj: str, slug: str
    ) -> str:
        links = pr_data.get("links")
        if isinstance(links, Mapping):
            self_links = links.get("self")
            if isinstance(self_links, list):
                for entry in self_links:
                    if isinstance(entry, Mapping):
                        href = str(entry.get("href") or "").strip()
                        if href and "/rest/api/" not in href:
                            return href
        enc_proj = urllib.parse.quote(proj, safe="")
        enc_slug = urllib.parse.quote(slug, safe="")
        return f"{base_url}/projects/{enc_proj}/repos/{enc_slug}/pull-requests/{pr_id}"

    def _fetch_build_statuses(
        self, base_url: str, sha: str
    ) -> tuple[list[dict[str, Any]] | None, str | None]:
        """Paginate Bitbucket Server build statuses fail-closed."""
        if not sha:
            return [], None
        enc_sha = urllib.parse.quote(sha, safe="")
        collected: list[dict[str, Any]] = []
        start: int | None = None
        seen_starts: set[int] = set()

        for _ in range(_MAX_PAGES):
            url = f"{base_url}/rest/build-status/1.0/commits/{enc_sha}"
            if start is not None:
                url = f"{url}?start={start}"
            resp = self._api_request("GET", url)
            if not (200 <= resp.status < 300):
                return None, f"build status check unavailable (HTTP {resp.status})"
            if not resp.body:
                return None, "build status check unavailable (empty page)"
            try:
                payload = resp.json()
            except json.JSONDecodeError:
                return None, "build status check unavailable (invalid JSON)"
            if not isinstance(payload, Mapping):
                return None, "build status check unavailable (unexpected response)"

            values = payload.get("values")
            if isinstance(values, list):
                collected.extend(item for item in values if isinstance(item, dict))

            if payload.get("isLastPage", True) is not False:
                break
            next_start = payload.get("nextPageStart")
            if (
                type(next_start) is not int
                or next_start <= (start or 0)
                or next_start in seen_starts
            ):
                return None, "build status check unavailable (invalid nextPageStart)"
            seen_starts.add(next_start)
            start = next_start

        else:
            return None, "build status check unavailable (pagination limit)"
        return collected, None

    def _is_mergeable(
        self, repo_api: str, pr_data: Mapping[str, Any], pr_id: int, state: PullRequestState
    ) -> bool:
        if state != PullRequestState.OPEN:
            return True
        resp = self._api_request("GET", f"{repo_api}/pull-requests/{pr_id}/merge")
        if 200 <= resp.status < 300 and resp.body:
            try:
                merge_info = resp.json()
                if isinstance(merge_info, Mapping):
                    if merge_info.get("conflicted") is True:
                        return False
                    outcome = str(merge_info.get("outcome") or "").strip().upper()
                    return outcome != "CONFLICTED"
            except json.JSONDecodeError:
                return False
        if not (200 <= resp.status < 300):
            return False
        props = pr_data.get("properties")
        if isinstance(props, Mapping):
            merge_res = props.get("mergeResult")
            if isinstance(merge_res, Mapping):
                outcome = str(merge_res.get("outcome") or "").strip().upper()
                if outcome == "CONFLICTED":
                    return False
        return True

    def _approval_activity(self, repo_api: str, pr_id: int) -> Iterable[tuple[Any, Any]]:
        url = f"{repo_api}/pull-requests/{pr_id}/activities?limit=100"
        for item in self._list_values(url):
            if item.get("action") == "APPROVED":
                yield item.get("user"), item.get("createdDate")

    def _hydrate_pr(self, pr_data: Mapping[str, Any]) -> PullRequestInfo:
        base_url, project_key, repo_slug, repo_api = self._repo_prefix()
        pr_id = int(pr_data["id"])
        from_ref = pr_data.get("fromRef")
        to_ref = pr_data.get("toRef")
        branch_name = ""
        head_sha = ""
        if isinstance(from_ref, Mapping):
            branch_name = str(
                from_ref.get("displayId")
                or str(from_ref.get("id") or "").removeprefix("refs/heads/")
            )
            head_sha = str(from_ref.get("latestCommit") or "")
        target_branch = ""
        if isinstance(to_ref, Mapping):
            target_branch = str(
                to_ref.get("displayId") or str(to_ref.get("id") or "").removeprefix("refs/heads/")
            )

        state = map_bitbucket_pr_state(pr_data.get("state"))
        approved = _is_server_pr_approved(
            pr_data,
            approval_policy=self.approval_policy,
            bot_identities=self._effective_bot_identities(),
        )
        statuses, status_error = self._fetch_build_statuses(base_url, head_sha)
        checks_status, checks_summary = rollup_bitbucket_build_statuses(
            statuses,
            status_error=status_error,
            ignored_pending_status_contexts=self.ignored_pending_status_contexts,
        )
        mergeable = self._is_mergeable(repo_api, pr_data, pr_id, state)
        merge_sha: str | None = None
        if state == PullRequestState.MERGED:
            props = pr_data.get("properties")
            if isinstance(props, Mapping):
                mc = props.get("mergeCommit")
                if isinstance(mc, Mapping):
                    mc_id = mc.get("id")
                    if isinstance(mc_id, str) and mc_id.strip():
                        merge_sha = mc_id.strip()
            if merge_sha is None:
                mc = pr_data.get("mergeCommit")
                if isinstance(mc, Mapping):
                    mc_id = mc.get("id")
                    if isinstance(mc_id, str) and mc_id.strip():
                        merge_sha = mc_id.strip()

        web_url = self._canonical_pr_url(pr_data, pr_id, base_url, project_key, repo_slug)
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
                pr_data.get("createdDate"),
                qualifying_approval_dates(
                    (
                        item
                        for key in ("reviewers", "participants")
                        for item in (pr_data.get(key) or [])
                        if _is_server_pr_approved(
                            {"fromRef": from_ref, key: [item]},
                            approval_policy=self.approval_policy,
                            bot_identities=self._effective_bot_identities(),
                        )
                    ),
                    date_key=None,
                    history=lambda: self._approval_activity(repo_api, pr_id),
                )
                if approved
                else (),
            ),
            checks_status=checks_status,
            checks_summary=checks_summary,
            mergeable=mergeable,
        )

    def _list_prs(
        self, query: str, *, strict: bool = False, max_pages: int = _MAX_PAGES
    ) -> list[dict[str, Any]]:
        _base, _proj, _slug, repo_api = self._repo_prefix()
        return self._list_values(
            f"{repo_api}/pull-requests?{query}", strict=strict, max_pages=max_pages
        )

    def _list_values(
        self, initial_url: str, *, strict: bool = False, max_pages: int = _MAX_PAGES
    ) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        start: int | None = None
        seen_starts: set[int] = set()
        for _ in range(max_pages):
            url = initial_url
            if start is not None:
                url = f"{url}&start={start}"
            data = self._api_json("GET", url)
            values = data.get("values") if isinstance(data, Mapping) else None
            if not isinstance(values, list):
                if strict:
                    raise GitHostError(
                        "Expected 'values' array from Bitbucket Server pull-requests"
                    )
                break
            for item in values:
                if isinstance(item, Mapping):
                    collected.append(dict(item))
            if not isinstance(data, Mapping) or data.get("isLastPage", True) is not False:
                break
            next_start = data.get("nextPageStart")
            if not isinstance(next_start, int) or next_start in seen_starts:
                raise GitHostError("Invalid Bitbucket Server PR pagination")
            seen_starts.add(next_start)
            start = next_start
        else:
            raise GitHostError("Bitbucket Server PR pagination limit")
        return collected

    def _find_raw_pr(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> dict[str, Any] | None:
        _base, _proj, _slug, repo_api = self._repo_prefix()
        if pr_number is not None:
            data = self._api_json("GET", f"{repo_api}/pull-requests/{pr_number}", allow_404=True)
            return dict(data) if isinstance(data, Mapping) else None

        encoded_ref = urllib.parse.quote(f"refs/heads/{branch_name}", safe="")
        for state_param in ("OPEN", "ALL"):
            query = f"state={state_param}&direction=OUTGOING&at={encoded_ref}&limit=100"
            items = self._list_prs(query, strict=True)
            matched: list[dict[str, Any]] = []
            for item in items:
                from_ref = item.get("fromRef")
                if not isinstance(from_ref, Mapping):
                    continue
                from_name = str(
                    from_ref.get("displayId")
                    or str(from_ref.get("id") or "").removeprefix("refs/heads/")
                )
                if from_name == branch_name:
                    matched.append(item)
            if matched:
                for item in matched:
                    if str(item.get("state") or "").upper() == "OPEN":
                        return item
                return matched[0]
        return None

    def get_pull_request(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> PullRequestInfo | None:
        """Fetch Bitbucket Server PR state, approvals, build statuses, and mergeability."""
        raw = self._find_raw_pr(branch_name=branch_name, pr_number=pr_number)
        return self._hydrate_pr(raw) if raw is not None else None

    def list_open_pull_requests(self, branch_prefix: str = "fc/") -> list[PullRequestInfo]:
        """List all open Bitbucket Server Pull Requests matching `branch_prefix`."""
        results: list[PullRequestInfo] = []
        server_items = self._list_prs("state=OPEN&limit=100", strict=True)
        for item in server_items:
            from_ref = item.get("fromRef")
            from_name = (
                str(
                    from_ref.get("displayId")
                    or str(from_ref.get("id") or "").removeprefix("refs/heads/")
                )
                if isinstance(from_ref, Mapping)
                else ""
            )
            if branch_prefix and not from_name.startswith(branch_prefix):
                continue
            pr = self._hydrate_pr(item)
            if pr.state == PullRequestState.OPEN:
                results.append(pr)
        results.sort(key=lambda item: item.number)
        return results

    def _build_update_payload(
        self,
        existing_raw: Mapping[str, Any],
        *,
        pr_id: int,
        project_key: str,
        repo_slug: str,
        branch_name: str,
        target_branch: str,
        title: str,
        body: str,
        reviewers: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": pr_id,
            "version": int(existing_raw.get("version", 0)),
            "title": title,
            "description": body,
            "fromRef": {
                "id": f"refs/heads/{branch_name}",
                "repository": {"slug": repo_slug, "project": {"key": project_key}},
            },
            "toRef": {
                "id": f"refs/heads/{target_branch}",
                "repository": {"slug": repo_slug, "project": {"key": project_key}},
            },
        }
        reconciled_reviewers = _reconcile_server_reviewers(existing_raw, reviewers)
        if reconciled_reviewers is not None:
            payload["reviewers"] = reconciled_reviewers
        return payload

    def _update_existing_pr(
        self,
        existing: Mapping[str, Any],
        *,
        project_key: str,
        repo_slug: str,
        repo_api: str,
        branch_name: str,
        target_branch: str,
        title: str,
        body: str,
        reviewers: Iterable[str] | None = None,
    ) -> PullRequestInfo:
        pr_id = int(existing["id"])
        update_payload = self._build_update_payload(
            existing,
            pr_id=pr_id,
            project_key=project_key,
            repo_slug=repo_slug,
            branch_name=branch_name,
            target_branch=target_branch,
            title=title,
            body=body,
            reviewers=reviewers,
        )
        resp = self._api_request("PUT", f"{repo_api}/pull-requests/{pr_id}", payload=update_payload)
        if resp.status == 409:
            latest = self._find_raw_pr(branch_name=branch_name, pr_number=pr_id)
            if latest is not None:
                retry_payload = self._build_update_payload(
                    latest,
                    pr_id=pr_id,
                    project_key=project_key,
                    repo_slug=repo_slug,
                    branch_name=branch_name,
                    target_branch=target_branch,
                    title=title,
                    body=body,
                    reviewers=reviewers,
                )
                resp = self._api_request(
                    "PUT", f"{repo_api}/pull-requests/{pr_id}", payload=retry_payload
                )
        if not (200 <= resp.status < 300):
            detail = self._scrub(resp.text.strip() or f"HTTP {resp.status}")
            raise GitHostError(
                self._format_http_error(
                    f"Bitbucket Server PR #{pr_id} update failed (HTTP {resp.status}): {detail}"
                )
            )
        try:
            updated_raw = resp.json() if resp.body else {}
        except json.JSONDecodeError as exc:
            raise GitHostError(
                self._scrub(f"Invalid JSON from Bitbucket Server PR update: {exc}")
            ) from exc
        if isinstance(updated_raw, Mapping) and "id" in updated_raw:
            return self._hydrate_pr(updated_raw)
        refreshed = self.get_pull_request(branch_name=branch_name, pr_number=pr_id)
        if refreshed is None:
            raise GitHostError(f"Bitbucket Server PR #{pr_id} disappeared after update")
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
        """Push `branch_name` and create or update the Bitbucket Server PR (handling 409)."""
        push_remote_branch(
            branch_name=branch_name,
            head_sha=head_sha,
            force_push=force_push,
            push_branch=self.push_branch and refresh_number is None,
            repo_locks=self.repo_locks,
            run_git=self._exec_git,
        )

        title = f"{spec.id}: {spec.title}"
        desired_reviewers = _normalize_desired_reviewers(spec.reviewers)
        _base, project_key, repo_slug, repo_api = self._repo_prefix()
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
                existing,
                project_key=project_key,
                repo_slug=repo_slug,
                repo_api=repo_api,
                branch_name=branch_name,
                target_branch=target_branch,
                title=title,
                body=body,
                reviewers=desired_reviewers,
            )

        create_payload: dict[str, Any] = {
            "title": title,
            "description": body,
            "fromRef": {
                "id": f"refs/heads/{branch_name}",
                "repository": {"slug": repo_slug, "project": {"key": project_key}},
            },
            "toRef": {
                "id": f"refs/heads/{target_branch}",
                "repository": {"slug": repo_slug, "project": {"key": project_key}},
            },
        }
        if desired_reviewers:
            create_payload["reviewers"] = [{"user": {"name": h}} for h in desired_reviewers]
        create_resp = self._api_request("POST", f"{repo_api}/pull-requests", payload=create_payload)
        if create_resp.status == 409:
            race_existing = self._find_raw_pr(branch_name=branch_name)
            if race_existing is not None and map_bitbucket_pr_state(race_existing.get("state")) == (
                PullRequestState.OPEN
            ):
                return self._update_existing_pr(
                    race_existing,
                    project_key=project_key,
                    repo_slug=repo_slug,
                    repo_api=repo_api,
                    branch_name=branch_name,
                    target_branch=target_branch,
                    title=title,
                    body=body,
                    reviewers=desired_reviewers,
                )

        if not (200 <= create_resp.status < 300):
            detail = self._scrub(create_resp.text.strip() or f"HTTP {create_resp.status}")
            raise GitHostError(
                self._format_http_error(
                    f"Bitbucket Server PR creation failed (HTTP {create_resp.status}): {detail}"
                )
            )
        try:
            created = create_resp.json() if create_resp.body else {}
        except json.JSONDecodeError as exc:
            raise GitHostError(
                self._scrub(f"Invalid JSON from Bitbucket Server PR create: {exc}")
            ) from exc

        if isinstance(created, Mapping) and "id" in created:
            return self._hydrate_pr(created)
        fetched = self.get_pull_request(branch_name=branch_name)
        if fetched is None:
            raise GitHostError(
                f"Bitbucket Server PR for branch {branch_name!r} not visible after creation"
            )
        return fetched

    def get_failed_checks_log(
        self, *, pr_number: int, head_sha: str, max_bytes: int = 12288
    ) -> str:
        """Fetch bounded UTF-8 failed Bitbucket Server build-status diagnostics."""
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

            base_url, _proj, _slug, _repo_api = self._repo_prefix()
            statuses, _err = self._fetch_build_statuses(base_url, effective_sha)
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
        """Publish a review or verification comment on Bitbucket Server PR `#pr_number`."""
        _base, _proj, _slug, repo_api = self._repo_prefix()
        self._api_json(
            "POST",
            f"{repo_api}/pull-requests/{pr_number}/comments",
            payload={"text": body},
        )

    def approve_pull_request(
        self, *, pr_number: int, approver: str = "engineer"
    ) -> PullRequestInfo:
        """Approve Bitbucket Server PR `#pr_number` using `human_token_env`."""
        _ = approver
        _base, _proj, _slug, repo_api = self._repo_prefix()
        self._api_json(
            "POST",
            f"{repo_api}/pull-requests/{pr_number}/approve",
            payload={},
            use_human_token=True,
        )
        refreshed = self.get_pull_request(branch_name="", pr_number=pr_number)
        if refreshed is None:
            raise GitHostError(f"Bitbucket Server PR #{pr_number} not found after human approval")
        return refreshed

    def _delete_source_branch_best_effort(
        self,
        *,
        base_url: str,
        project_key: str,
        repo_slug: str,
        branch_name: str,
        expected_head: str,
    ) -> None:
        cleaned = branch_name.strip().removeprefix("refs/heads/")
        if not cleaned:
            return
        enc_proj = urllib.parse.quote(project_key, safe="")
        enc_slug = urllib.parse.quote(repo_slug, safe="")
        url = f"{base_url}/rest/branch-utils/1.0/projects/{enc_proj}/repos/{enc_slug}/branches"
        with contextlib.suppress(Exception):
            # Best-effort cleanup: never fail an already completed merge
            self._api_request(
                "DELETE",
                url,
                payload={
                    "name": f"refs/heads/{cleaned}",
                    "dryRun": False,
                    "endPoint": expected_head,
                },
            )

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
        """Merge Bitbucket Server PR `#pr_number`, optionally delete source branch, and refresh."""
        strategy_map = {
            MergeStrategy.SQUASH: "squash",
            MergeStrategy.SQUASH_FF_ONLY: "squash-ff-only",
            MergeStrategy.MERGE: "merge-commit",
            MergeStrategy.REBASE: "rebase-ff-only",
        }
        strategy_id = strategy_map.get(merge_strategy)
        if strategy_id is None:
            raise GitHostError(
                f"MergeStrategy.{merge_strategy.name} ({merge_strategy.value!r}) is not supported "
                "by Bitbucket Server."
            )
        with self.repo_locks.merge_branch(target_branch):
            base_url, project_key, repo_slug, repo_api = self._repo_prefix()
            raw_pr = self._find_raw_pr(branch_name="", pr_number=pr_number)
            if raw_pr is None:
                raise GitHostError(f"Bitbucket Server PR #{pr_number} not found")

            def check_refs(data: Mapping[str, Any], head: str | None) -> str:
                source = data.get("fromRef")
                target = data.get("toRef")
                sha = source.get("latestCommit") if isinstance(source, Mapping) else None
                if not isinstance(sha, str) or not sha or (head is not None and sha != head):
                    raise GitHostError(f"Bitbucket Server PR #{pr_number} source head SHA changed")
                if (
                    not isinstance(target, Mapping)
                    or target.get("displayId", target_branch) != target_branch
                    or (target.get("id") or f"refs/heads/{target.get('displayId')}")
                    != f"refs/heads/{target_branch}"
                ):
                    raise GitHostError(f"Bitbucket Server PR #{pr_number} target branch changed")
                return sha

            original_head = check_refs(raw_pr, expected_head_sha)
            source_branch = ""
            from_ref = raw_pr.get("fromRef")
            if isinstance(from_ref, Mapping):
                source_branch = str(
                    from_ref.get("displayId")
                    or str(from_ref.get("id") or "").removeprefix("refs/heads/")
                ).strip()

            version = int(raw_pr.get("version", 0))
            resp = self._api_request(
                "POST",
                f"{repo_api}/pull-requests/{pr_number}/merge?version={version}",
                payload={
                    "version": version,
                    "message": commit_title,
                    "strategyId": strategy_id,
                },
            )
            if resp.status == 409:
                latest = self._find_raw_pr(branch_name="", pr_number=pr_number)
                if latest is not None:
                    check_refs(latest, original_head)
                    latest_version = int(latest.get("version", 0))
                    if latest_version != version:
                        resp = self._api_request(
                            "POST",
                            f"{repo_api}/pull-requests/{pr_number}/merge?version={latest_version}",
                            payload={
                                "version": latest_version,
                                "message": commit_title,
                                "strategyId": strategy_id,
                            },
                        )
            if not (200 <= resp.status < 300):
                detail = self._scrub(resp.text.strip() or f"HTTP {resp.status}")
                raise GitHostError(
                    self._format_http_error(
                        f"Bitbucket Server PR #{pr_number} merge failed "
                        f"(HTTP {resp.status}): {detail}"
                    )
                )
            try:
                merged = resp.json() if resp.body else {}
            except json.JSONDecodeError as exc:
                raise GitHostError(
                    self._scrub(f"Invalid JSON from Bitbucket Server merge: {exc}")
                ) from exc

            if (
                not isinstance(merged, Mapping)
                or merged.get("state") != "MERGED"
                or resp.status == 202
            ):
                raise GitHostError("Bitbucket Server merge unconfirmed")
            props = merged.get("properties")
            mc = (props.get("mergeCommit") if isinstance(props, Mapping) else None) or merged.get(
                "mergeCommit"
            )
            sha = mc.get("id") if isinstance(mc, Mapping) else None
            if not isinstance(sha, str) or not sha.strip():
                raise GitHostError("Bitbucket Server merge commit missing")
            source_repo = from_ref.get("repository") if isinstance(from_ref, Mapping) else None
            target_ref = raw_pr.get("toRef")
            target_repo = target_ref.get("repository") if isinstance(target_ref, Mapping) else None
            if (
                delete_source_branch
                and source_branch
                and source_branch != target_branch
                and isinstance(source_repo, Mapping)
                and isinstance(target_repo, Mapping)
                and source_repo.get("id") is not None
                and source_repo["id"] == target_repo.get("id")
            ):
                self._delete_source_branch_best_effort(
                    base_url=base_url,
                    project_key=project_key,
                    repo_slug=repo_slug,
                    branch_name=source_branch,
                    expected_head=original_head,
                )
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
        """Publish a Bitbucket Server build status for `sha`."""
        clean_sha = validate_commit_sha(sha)
        clean_context = context.strip()
        if not clean_context:
            raise GitHostError("Commit status context cannot be empty")

        bb_state = map_bitbucket_build_state(state)
        base_url, project_key, repo_slug, _repo_api = self._repo_prefix()
        enc_proj = urllib.parse.quote(project_key, safe="")
        enc_slug = urllib.parse.quote(repo_slug, safe="")
        fallback_url = f"{base_url}/projects/{enc_proj}/repos/{enc_slug}/commits/{clean_sha}"
        payload: dict[str, Any] = {
            "state": bb_state,
            "key": clean_context,
            "name": clean_context,
            "url": target_url or fallback_url,
        }
        if description:
            payload["description"] = description[:255]
        enc_sha = urllib.parse.quote(clean_sha, safe="")
        self._api_json(
            "POST",
            f"{base_url}/rest/build-status/1.0/commits/{enc_sha}",
            payload=payload,
        )
