"""Typed `GitHubCLIAdapter` wrapping `gh pr` commands and auto-refreshing GitHub App auth."""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from forgecruise.config import (
    ENV_GITHUB_APP_PRIVATE_KEY,
    ENV_GITHUB_APP_PRIVATE_KEY_B64,
    ENV_GITHUB_APP_PRIVATE_KEY_PATH,
    ApprovalPolicyConfig,
    GitHubAppConfig,
)
from forgecruise.hosts._common import (
    DEFAULT_GIT_TIMEOUT_SEC,
    DEFAULT_HTTP_RETRY_ATTEMPTS,
    DEFAULT_HTTP_RETRY_BASE_DELAY_SEC,
    NormalizedReviewerVerdict,
    SubprocessFn,
    approval_time_floor,
    bound_ci_log,
    build_host_subprocess_env,
    check_branch_arg,
    check_refresh_target,
    default_http_request,
    ensure_remote_branch,
    evaluate_pr_approval,
    execute_http_with_retry,
    normalize_ignored_pending_contexts,
    push_remote_branch,
    run_host_git,
    scrub_secrets,
    truncate_utf8,
    validate_commit_sha,
)
from forgecruise.hosts._common import GitHostError as GitHostError
from forgecruise.models import (
    CheckStatus,
    MergeStrategy,
    PullRequestInfo,
    PullRequestState,
    SpecContract,
)
from forgecruise.workspace import GitRepoLocks

SignFn = Callable[[bytes, Path], bytes]
HttpPostFn = Callable[[str, dict[str, str]], dict[str, Any]]
HttpGetFn = Callable[[str, dict[str, str]], dict[str, Any]]

# Re-export private aliases kept for internal backward compatibility
_bound_ci_log = bound_ci_log
_truncate_utf8 = truncate_utf8

_PEM_BEGIN_RE = re.compile(r"-{5}BEGIN [A-Z0-9 ]*PRIVATE KEY-{5}")
_PEM_END_RE = re.compile(r"-{5}END [A-Z0-9 ]*PRIVATE KEY-{5}")
_ACTIONS_RUN_ID_RE = re.compile(r"/actions/runs/(\d+)")

DEFAULT_GH_TIMEOUT_SEC = 60
_OPEN_PR_PAGE_LIMIT = 100
_MAX_GRAPHQL_PAGES = 50

GH_PR_JSON_FIELDS = (
    "number,url,createdAt,headRefName,baseRefName,headRefOid,mergeCommit,state,"
    "reviewDecision,latestReviews,mergeStateStatus,statusCheckRollup"
)

_PR_GRAPHQL_NODE_FIELDS = """
        number
        url
        createdAt
        headRefName
        baseRefName
        headRefOid
        mergeCommit {
          oid
        }
        state
        reviewDecision
        mergeStateStatus
        latestReviews: latestOpinionatedReviews(first: 100) {
          pageInfo {
            hasNextPage
          }
          nodes {
            state
            submittedAt
            commit {
              oid
            }
            author {
              __typename
              login
            }
          }
        }
        commits(last: 1) {
          nodes {
            commit {
              statusCheckRollup {
                contexts(first: 100) {
                  pageInfo { hasNextPage }
                  nodes {
                    __typename
                    ... on CheckRun {
                      name
                      status
                      conclusion
                      detailsUrl
                    }
                    ... on StatusContext {
                      context
                      state
                      targetUrl
                    }
                  }
                }
              }
            }
          }
        }
""".strip()

_OPEN_PRS_GRAPHQL_QUERY = f"""
query($owner: String!, $repo: String!, $endCursor: String) {{
  repository(owner: $owner, name: $repo) {{
    pullRequests(
      states: [OPEN],
      first: 100,
      after: $endCursor,
      orderBy: {{field: CREATED_AT, direction: ASC}}
    ) {{
      pageInfo {{
        hasNextPage
        endCursor
      }}
      nodes {{
        {_PR_GRAPHQL_NODE_FIELDS}
      }}
    }}
  }}
}}
""".strip()

_PR_BY_NUMBER_GRAPHQL_QUERY = f"""
query($owner: String!, $repo: String!, $number: Int!) {{
  repository(owner: $owner, name: $repo) {{
    pullRequest(number: $number) {{
      {_PR_GRAPHQL_NODE_FIELDS}
    }}
  }}
}}
""".strip()

FAILED_CHECK_CONCLUSIONS = frozenset(
    {
        "ACTION_REQUIRED",
        "CANCELLED",
        "ERROR",
        "FAILURE",
        "STALE",
        "STARTUP_FAILURE",
        "TIMED_OUT",
    }
)
_PASSED_CHECK_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_FAILED_STATUS_STATES = frozenset({"ERROR", "FAILURE"})
_PENDING_STATUS_STATES = frozenset({"PENDING", "EXPECTED"})
_PASSED_STATUS_STATES = frozenset({"SUCCESS"})

_GENUINE_MERGE_CONFLICT_MARKERS: tuple[str, ...] = (
    "merge conflict",
    "conflict",
    "cannot be cleanly",
    "dirty",
)
_TRANSIENT_MERGE_ERROR_MARKERS: tuple[str, ...] = (
    "base branch was modified",
    "head branch was modified",
    "not mergeable",
    "mergeability",
    "try again",
)
_TRANSIENT_GH_ERROR_MARKERS: tuple[str, ...] = (
    "something went wrong while executing your query",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "tls handshake timeout",
    "connection reset",
    "i/o timeout",
    "connection refused",
    "temporary failure in name resolution",
)
_ALREADY_EXISTS_PR_MARKERS: tuple[str, ...] = (
    "already exists",
    "a pull request for branch",
    "http 409",
    "status 409",
)

_GH_TOKEN_KEYS = frozenset(
    {"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"}
)
_GH_EXTRA_ENV_ALLOW: frozenset[str] = frozenset(
    {
        "GH_CONFIG_DIR",
        "GH_ENTERPRISE_TOKEN",
        "GH_HOST",
        "GH_REPO",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "NO_COLOR",
    }
)


def _is_transient_merge_error(detail: str) -> bool:
    lowered = detail.lower()
    if any(marker in lowered for marker in _GENUINE_MERGE_CONFLICT_MARKERS):
        return False
    return any(marker in lowered for marker in _TRANSIENT_MERGE_ERROR_MARKERS)


def _is_transient_gh_error(detail: str) -> bool:
    lowered = detail.lower()
    if re.search(
        r"\b(?:401|403|422|unauthorized|forbidden|bad credentials|permission denied|"
        r"authentication failed|validation|conflict|already exists|schema|invalid json)\b",
        lowered,
    ):
        return False
    if re.search(r"\b(?:http|status(?: code)?)[ :]+50[234]\b|\beof\s*$", lowered):
        return True
    return any(marker in lowered for marker in _TRANSIENT_GH_ERROR_MARKERS)


def _is_already_exists_pr_error(detail: str) -> bool:
    lowered = detail.lower()
    return any(marker in lowered for marker in _ALREADY_EXISTS_PR_MARKERS)


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _normalize_pem_text(raw: str) -> str:
    cleaned = raw.strip().replace("\r\n", "\n").replace("\r", "\n")
    if "\\n" in cleaned and "\n" not in cleaned:
        cleaned = cleaned.replace("\\n", "\n")
    return cleaned.strip() + "\n"


def _looks_like_pem_private_key(text: str) -> bool:
    return bool(_PEM_BEGIN_RE.search(text) and _PEM_END_RE.search(text))


def decode_private_key_material(
    raw: str,
    *,
    encoding: Literal["auto", "pem", "base64"] = "auto",
) -> bytes:
    """Validate and decode PEM or base64-encoded GitHub App private key material."""
    stripped = raw.strip()
    if not stripped:
        raise GitHostError("GitHub App private key material is empty")

    if encoding in {"auto", "pem"}:
        normalized = _normalize_pem_text(stripped)
        if _looks_like_pem_private_key(normalized):
            return normalized.encode("utf-8")
        if encoding == "pem":
            raise GitHostError("Invalid GitHub App private key: expected PEM private key text")

    compact = re.sub(r"\s+", "", stripped)
    try:
        decoded_bytes = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise GitHostError(
            "Invalid GitHub App private key: expected PEM text or valid base64-encoded PEM"
        ) from exc

    try:
        decoded_text = decoded_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GitHostError("Decoded GitHub App private key is not valid UTF-8 PEM text") from exc

    normalized = _normalize_pem_text(decoded_text)
    if not _looks_like_pem_private_key(normalized):
        raise GitHostError("Decoded base64 material is not a valid PEM private key")
    return normalized.encode("utf-8")


class GitHubAppVerification(BaseModel):
    """Read-only verification summary for a GitHub App installation (never contains secrets)."""

    app_id: int
    installation_id: int
    bot_name: str
    bot_email: str | None = None
    key_source: str
    expires_at: str | None = None
    permissions: dict[str, str] = Field(default_factory=dict)
    repository_selection: str | None = None
    repositories: list[str] = Field(default_factory=list)


def _default_openssl_sign(signing_input: bytes, key_path: Path) -> bytes:
    openssl_bin = shutil.which("openssl") or "/usr/bin/openssl"
    try:
        proc = subprocess.run(
            [openssl_bin, "dgst", "-sha256", "-sign", str(key_path)],
            input=signing_input,
            capture_output=True,
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitHostError(f"Timed out signing GitHub App JWT with {key_path}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip() or f"exit {proc.returncode}"
        raise GitHostError(f"Failed to sign GitHub App JWT with {key_path}: {detail}")
    return proc.stdout


def _default_http_post(url: str, headers: dict[str, str]) -> dict[str, Any]:
    resp = execute_http_with_retry(
        default_http_request,
        "POST",
        url,
        headers,
        None,
        15,
    )
    if not (200 <= resp.status < 300):
        body = scrub_secrets(resp.text.strip())
        raise GitHostError(f"GitHub App token request failed (HTTP {resp.status}): {body}")
    try:
        payload: Any = resp.json()
    except json.JSONDecodeError as exc:
        raise GitHostError(f"GitHub App token request returned invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise GitHostError("Expected JSON object from GitHub App access_tokens endpoint")
    return payload


def _default_http_get(url: str, headers: dict[str, str]) -> dict[str, Any]:
    resp = execute_http_with_retry(
        default_http_request,
        "GET",
        url,
        headers,
        None,
        15,
    )
    if not (200 <= resp.status < 300):
        body = scrub_secrets(resp.text.strip())
        raise GitHostError(f"GitHub App API GET failed (HTTP {resp.status}): {body}")
    try:
        payload: Any = resp.json()
    except json.JSONDecodeError as exc:
        raise GitHostError(f"GitHub App API GET returned invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise GitHostError("Expected JSON object from GitHub App API endpoint")
    return payload


def _parse_iso_epoch(raw: Any, fallback: float) -> float:
    if not isinstance(raw, str) or not raw.strip():
        return fallback
    try:
        normalized = raw.strip().replace("Z", "+00:00")
        return datetime.fromisoformat(normalized).timestamp()
    except ValueError:
        return fallback


class GitHubAppTokenProvider:
    """Thread-safe, auto-refreshing GitHub App Installation Access Token provider."""

    def __init__(
        self,
        config: GitHubAppConfig,
        *,
        refresh_margin_sec: int = 300,
        sign_fn: SignFn | None = None,
        http_post_fn: HttpPostFn | None = None,
        http_get_fn: HttpGetFn | None = None,
        clock_fn: Callable[[], float] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.config = config
        self.refresh_margin_sec = refresh_margin_sec
        self._sign_fn: SignFn = sign_fn or _default_openssl_sign
        self._http_post_fn: HttpPostFn = http_post_fn or _default_http_post
        self._http_get_fn: HttpGetFn = http_get_fn or _default_http_get
        self._clock_fn: Callable[[], float] = clock_fn or time.time
        self._env_override = env
        self._lock = threading.Lock()
        self._cached_token: str | None = None
        self._expires_at: float = 0.0

    def _env(self) -> Mapping[str, str]:
        return os.environ if self._env_override is None else self._env_override

    def _sign_ephemeral_pem(self, signing_input: bytes, pem_bytes: bytes) -> bytes:
        with tempfile.TemporaryDirectory(prefix="fc-github-app-") as tmp_dir:
            key_file = Path(tmp_dir) / "key.pem"
            fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(pem_bytes)
                return self._sign_fn(signing_input, key_file)
            finally:
                try:
                    if key_file.exists():
                        key_file.write_bytes(b"\x00" * len(pem_bytes))
                        key_file.unlink()
                except OSError:
                    pass

    def _sign_with_resolved_key(self, signing_input: bytes) -> tuple[bytes, str]:
        env = self._env()
        raw_pem = env.get(ENV_GITHUB_APP_PRIVATE_KEY, "").strip()
        if raw_pem:
            pem_bytes = decode_private_key_material(raw_pem, encoding="pem")
            return self._sign_ephemeral_pem(signing_input, pem_bytes), (
                f"env:{ENV_GITHUB_APP_PRIVATE_KEY}"
            )

        raw_b64 = env.get(ENV_GITHUB_APP_PRIVATE_KEY_B64, "").strip()
        if raw_b64:
            pem_bytes = decode_private_key_material(raw_b64, encoding="base64")
            return self._sign_ephemeral_pem(signing_input, pem_bytes), (
                f"env:{ENV_GITHUB_APP_PRIVATE_KEY_B64}"
            )

        override_path = env.get(ENV_GITHUB_APP_PRIVATE_KEY_PATH, "").strip()
        key_path = self.config.resolved_private_key_path(env)
        source = (
            f"env:{ENV_GITHUB_APP_PRIVATE_KEY_PATH}:{key_path}"
            if override_path
            else f"file:{key_path}"
        )
        if not key_path.is_file():
            raise GitHostError(f"GitHub App private key file not found: {key_path}")
        return self._sign_fn(signing_input, key_path), source

    def _mint_locked(self, now: float) -> tuple[str, dict[str, Any], str]:
        iat = int(now) - 60
        exp = int(now) + 540
        header = _b64u(
            json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("ascii")
        )
        payload = _b64u(
            json.dumps(
                {"iat": iat, "exp": exp, "iss": str(self.config.app_id)},
                separators=(",", ":"),
            ).encode("ascii")
        )
        signing_input = f"{header}.{payload}".encode("ascii")
        signature, key_source = self._sign_with_resolved_key(signing_input)
        app_jwt = f"{header}.{payload}.{_b64u(signature)}"

        base = self.config.api_base_url.rstrip("/")
        url = f"{base}/app/installations/{self.config.installation_id}/access_tokens"
        headers = {
            "Authorization": f"Bearer {app_jwt}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": self.config.bot_name,
        }
        data = self._http_post_fn(url, headers)
        token = data.get("token")
        if not isinstance(token, str) or not token.strip():
            raise GitHostError("GitHub App access_tokens response omitted 'token'")

        self._cached_token = token.strip()
        self._expires_at = _parse_iso_epoch(data.get("expires_at"), fallback=now + 3600.0)
        return self._cached_token, data, key_source

    def get_token(self) -> str:
        """Return a valid installation token, auto-minting/refreshing before expiry."""
        with self._lock:
            now = self._clock_fn()
            if self._cached_token and now < (self._expires_at - self.refresh_margin_sec):
                return self._cached_token
            token, _data, _source = self._mint_locked(now)
            return token

    def get_cached_token(self) -> str | None:
        """Return the currently cached installation token thread-safely, or None."""
        with self._lock:
            return self._cached_token

    def verify_installation(self) -> GitHubAppVerification:
        """Mint a fresh installation token and query accessible repositories (read-only)."""
        with self._lock:
            token, token_data, key_source = self._mint_locked(self._clock_fn())

        base = self.config.api_base_url.rstrip("/")
        repos_url = f"{base}/installation/repositories?per_page=100"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": self.config.bot_name,
        }
        repos_payload = self._http_get_fn(repos_url, headers)
        raw_repos = repos_payload.get("repositories")
        repositories: list[str] = []
        if isinstance(raw_repos, list):
            for entry in raw_repos:
                if isinstance(entry, dict) and isinstance(entry.get("full_name"), str):
                    repositories.append(entry["full_name"])
        repositories.sort()

        raw_perms = token_data.get("permissions")
        permissions: dict[str, str] = {}
        if isinstance(raw_perms, dict):
            permissions = {str(k): str(v) for k, v in sorted(raw_perms.items())}

        raw_expires = token_data.get("expires_at")
        raw_selection = token_data.get("repository_selection")
        return GitHubAppVerification(
            app_id=self.config.app_id,
            installation_id=self.config.installation_id,
            bot_name=self.config.bot_name,
            bot_email=self.config.bot_email,
            key_source=key_source,
            expires_at=str(raw_expires) if raw_expires is not None else None,
            permissions=permissions,
            repository_selection=str(raw_selection) if raw_selection is not None else None,
            repositories=repositories,
        )


def _extract_failed_action_run_ids(
    items: list[dict[str, Any]] | None, *, max_runs: int = 2
) -> list[str]:
    if not items or max_runs <= 0:
        return []
    run_ids: list[str] = []
    seen_run_ids: set[str] = set()
    seen_check_keys: set[tuple[str, str]] = set()

    for item in items:
        if not isinstance(item, dict):
            continue
        conclusion = str(item.get("conclusion") or "").upper()
        state = str(item.get("state") or "").upper()
        if not (conclusion in FAILED_CHECK_CONCLUSIONS or state in _FAILED_STATUS_STATES):
            continue

        url = str(item.get("detailsUrl") or item.get("targetUrl") or "")
        match = _ACTIONS_RUN_ID_RE.search(url)
        if match is None:
            continue

        run_id = match.group(1)
        if run_id in seen_run_ids:
            continue

        raw_name = str(item.get("name") or item.get("context") or "").strip()
        workflow_name = str(item.get("workflowName") or "").strip()
        if raw_name:
            check_key = (workflow_name.lower(), raw_name.lower())
            if check_key in seen_check_keys:
                continue
            seen_check_keys.add(check_key)

        seen_run_ids.add(run_id)
        run_ids.append(run_id)
        if len(run_ids) >= max_runs:
            break

    return run_ids


def _rollup_checks(
    items: list[dict[str, Any]] | None,
    *,
    ignored_pending_status_contexts: Iterable[str] = (),
) -> tuple[CheckStatus, str]:
    if not items:
        return CheckStatus.PASSED, "No status checks configured"

    ignored_contexts = normalize_ignored_pending_contexts(ignored_pending_status_contexts)
    failed_names: list[str] = []
    pending_names: list[str] = []
    counted = 0

    for item in items:
        if not isinstance(item, dict):
            continue
        typename = str(item.get("__typename") or "").strip()
        is_status_context = typename == "StatusContext" or (
            not typename
            and isinstance(item.get("context"), str)
            and "name" not in item
            and "status" not in item
            and "conclusion" not in item
        )
        status = str(item.get("status") or "").strip().upper()
        state = str(item.get("state") or "").strip().upper()
        conclusion = str(item.get("conclusion") or "").strip().upper()
        raw_context = item.get("context")
        exact_context = raw_context.strip() if isinstance(raw_context, str) else ""
        if (
            is_status_context
            and state == "PENDING"
            and exact_context
            and exact_context in ignored_contexts
        ):
            continue

        counted += 1
        name = str(item.get("name") or item.get("context") or "check")

        if conclusion in FAILED_CHECK_CONCLUSIONS or state in _FAILED_STATUS_STATES:
            failed_names.append(name)
        elif (
            (status and status != "COMPLETED")
            or state in _PENDING_STATUS_STATES
            or (state and state not in _PASSED_STATUS_STATES)
            or (conclusion and conclusion not in _PASSED_CHECK_CONCLUSIONS)
            or (status == "COMPLETED" and not conclusion and not state)
        ):
            pending_names.append(name)

    if counted == 0:
        return CheckStatus.PASSED, "No status checks configured"
    if failed_names:
        return CheckStatus.FAILED, f"Failed checks: {', '.join(failed_names)}"
    if pending_names:
        return CheckStatus.PENDING, f"Pending checks: {', '.join(pending_names)}"
    return CheckStatus.PASSED, f"{counted} check(s) green"


def _review_author_lacks_type(review: Mapping[str, Any]) -> bool:
    author = review.get("author") if "author" in review else review.get("user")
    if not isinstance(author, Mapping):
        return False
    raw_login = author.get("login")
    if not isinstance(raw_login, str) or not raw_login.strip():
        return False
    typename = str(author.get("__typename") or "").strip()
    author_type = str(author.get("type") or "").strip()
    has_bool_bot = isinstance(author.get("is_bot"), bool) or isinstance(author.get("isBot"), bool)
    return not (typename or author_type or has_bool_bot)


def _extract_review_commit_oid(review: Mapping[str, Any]) -> str | None:
    commit_obj = review.get("commit")
    if isinstance(commit_obj, Mapping):
        raw_oid = commit_obj.get("oid")
        if isinstance(raw_oid, str) and raw_oid.strip():
            return raw_oid.strip()
    raw_commit_id = review.get("commit_id")
    if isinstance(raw_commit_id, str) and raw_commit_id.strip():
        return raw_commit_id.strip()
    return None


def _needs_typed_review_hydration(data: Mapping[str, Any]) -> bool:
    """Return True when `gh pr view`/`gh pr list` JSON lacks typed/commit-bound review info."""
    review_decision = str(data.get("reviewDecision") or "").strip().upper()
    if review_decision not in {"", "APPROVED"}:
        return False

    raw_reviews = data.get("latestReviews")
    if not isinstance(raw_reviews, list) or not raw_reviews:
        return False

    raw_head = data.get("headRefOid")
    head_missing_or_malformed = not isinstance(raw_head, str) or not raw_head.strip()

    has_approved = False
    needs_hydration = False
    for review in raw_reviews:
        if not isinstance(review, Mapping):
            continue
        state = str(review.get("state") or "").strip().upper()
        if state == "CHANGES_REQUESTED":
            return False
        # A later comment can hide either an approval or a still-active veto.
        if state == "COMMENTED":
            return True
        if state == "APPROVED":
            has_approved = True
            if _review_author_lacks_type(review) or _extract_review_commit_oid(review) is None:
                needs_hydration = True

    if not has_approved:
        return False

    if head_missing_or_malformed:
        return True
    if "latestReviewsTruncated" not in data and len(raw_reviews) >= 100:
        return True
    return needs_hydration


def _extract_github_review_verdict(
    review: Mapping[str, Any],
    *,
    require_author_type: bool = False,
    head_sha: str | None = None,
) -> NormalizedReviewerVerdict:
    review_state = str(review.get("state") or "").strip().upper()
    blocking_veto = review_state == "CHANGES_REQUESTED"
    normalized_head = (
        head_sha.strip().lower() if isinstance(head_sha, str) and head_sha.strip() else None
    )
    review_commit_oid = _extract_review_commit_oid(review)
    is_approved = (
        review_state == "APPROVED"
        and normalized_head is not None
        and review_commit_oid is not None
        and review_commit_oid.lower() == normalized_head
    )

    author = review.get("author") if "author" in review else review.get("user")
    actors_list: list[str] = []
    is_bot = False
    ambiguous = False

    if author is not None:
        if not isinstance(author, Mapping):
            ambiguous = True
        else:
            raw_login = author.get("login")
            if raw_login is not None and not isinstance(raw_login, str):
                ambiguous = True
                login = ""
            else:
                login = raw_login.strip() if isinstance(raw_login, str) else ""

            typename = str(author.get("__typename") or "").strip().lower()
            author_type = str(author.get("type") or "").strip().lower()
            has_bool_bot = isinstance(author.get("is_bot"), bool) or isinstance(
                author.get("isBot"), bool
            )
            is_bot_flag = author.get("is_bot") is True or author.get("isBot") is True
            login_lower = login.lower()
            is_bot = (
                typename == "bot"
                or author_type == "bot"
                or is_bot_flag
                or login_lower.endswith("[bot]")
                or login_lower.startswith("app/")
            )
            has_author_type = bool(typename or author_type or has_bool_bot)
            if require_author_type and is_approved and not is_bot and not has_author_type:
                ambiguous = True

            if login:
                actors_list.append(login)
                if is_bot:
                    base = login[4:] if login_lower.startswith("app/") else login
                    slug = base[:-5] if base.lower().endswith("[bot]") else base
                    for candidate in (base, slug, f"{slug}[bot]" if slug else ""):
                        if candidate and candidate.lower() not in {a.lower() for a in actors_list}:
                            actors_list.append(candidate)

    return NormalizedReviewerVerdict(
        actors=tuple(actors_list),
        approved=is_approved,
        blocking_veto=blocking_veto,
        is_bot=is_bot,
        ambiguous_actor=ambiguous,
    )


def _is_pr_approved(
    data: dict[str, Any],
    *,
    approval_policy: ApprovalPolicyConfig | None = None,
    bot_identities: Iterable[str] = (),
) -> bool:
    review_decision = str(data.get("reviewDecision") or "").strip().upper()
    if review_decision in {"CHANGES_REQUESTED", "REVIEW_REQUIRED"}:
        return False
    if review_decision not in {"", "APPROVED"}:
        return False

    raw_head = data.get("headRefOid")
    if not isinstance(raw_head, str) or not raw_head.strip():
        return False
    head_sha = raw_head.strip()

    effective_policy = approval_policy if approval_policy is not None else ApprovalPolicyConfig()
    evidence_complete = not bool(data.get("latestReviewsTruncated"))
    has_explicit_truncation_flag = "latestReviewsTruncated" in data
    raw_reviews = data.get("latestReviews")

    review_items: list[Any]
    if isinstance(raw_reviews, Mapping):
        page_info = raw_reviews.get("pageInfo")
        if not isinstance(page_info, Mapping) or page_info.get("hasNextPage") is not False:
            evidence_complete = False
        nodes = raw_reviews.get("nodes")
        if not isinstance(nodes, list):
            return False
        total_count = raw_reviews.get("totalCount")
        if isinstance(total_count, int) and total_count > len(nodes):
            evidence_complete = False
        review_items = nodes
    elif isinstance(raw_reviews, list):
        review_items = raw_reviews
        if not has_explicit_truncation_flag and len(review_items) >= 100:
            evidence_complete = False
    else:
        return False

    verdicts: list[NormalizedReviewerVerdict] = []
    for review in review_items:
        if not isinstance(review, Mapping):
            evidence_complete = False
            continue
        if str(review.get("state") or "").strip().upper() == "COMMENTED":
            return False  # Unhydrated latestReviews cannot establish the active opinion.
        verdicts.append(
            _extract_github_review_verdict(
                review,
                require_author_type=effective_policy.ignore_bot_approvers,
                head_sha=head_sha,
            )
        )

    return evaluate_pr_approval(
        verdicts,
        policy=effective_policy,
        bot_identities=bot_identities,
        evidence_complete=evidence_complete,
    )


def _normalize_graphql_pr_node(node: Mapping[str, Any]) -> dict[str, Any]:
    latest_reviews: list[dict[str, Any]] = []
    latest_reviews_truncated = False
    raw_reviews = node.get("latestReviews")
    if isinstance(raw_reviews, Mapping):
        page_info = raw_reviews.get("pageInfo")
        if not isinstance(page_info, Mapping) or page_info.get("hasNextPage") is not False:
            latest_reviews_truncated = True
        nodes = raw_reviews.get("nodes")
        if isinstance(nodes, list):
            latest_reviews = [item for item in nodes if isinstance(item, dict)]
            if len(latest_reviews) != len(nodes):
                latest_reviews_truncated = True
            total_count = raw_reviews.get("totalCount")
            if isinstance(total_count, int) and total_count > len(latest_reviews):
                latest_reviews_truncated = True
        else:
            latest_reviews_truncated = True
    elif isinstance(raw_reviews, list):
        latest_reviews = [item for item in raw_reviews if isinstance(item, dict)]
        if len(latest_reviews) >= 100:
            latest_reviews_truncated = True

    rollup_items: list[dict[str, Any]] = []
    commits = node.get("commits")
    if isinstance(commits, Mapping) and isinstance(commits.get("nodes"), list) and commits["nodes"]:
        first_commit = commits["nodes"][0]
        if isinstance(first_commit, Mapping):
            commit_obj = first_commit.get("commit")
            if isinstance(commit_obj, Mapping):
                rollup = commit_obj.get("statusCheckRollup")
                if isinstance(rollup, Mapping):
                    contexts = rollup.get("contexts")
                    if isinstance(contexts, Mapping) and isinstance(contexts.get("nodes"), list):
                        page = contexts.get("pageInfo")
                        if isinstance(page, Mapping) and page.get("hasNextPage"):
                            raise GitHostError("Incomplete GitHub check contexts")
                        rollup_items = [
                            item for item in contexts["nodes"] if isinstance(item, dict)
                        ]

    return {
        "number": node["number"],
        "createdAt": node.get("createdAt"),
        "url": node.get("url") or "",
        "headRefName": node.get("headRefName") or "",
        "baseRefName": node.get("baseRefName") or "",
        "headRefOid": node.get("headRefOid") or "",
        "mergeCommit": node.get("mergeCommit"),
        "state": node.get("state") or "OPEN",
        "reviewDecision": node.get("reviewDecision") or "",
        "latestReviews": latest_reviews,
        "latestReviewsTruncated": latest_reviews_truncated,
        "mergeStateStatus": node.get("mergeStateStatus") or "CLEAN",
        "statusCheckRollup": rollup_items,
    }


def _parse_gh_pr_payload(
    data: dict[str, Any],
    *,
    approval_policy: ApprovalPolicyConfig | None = None,
    bot_identities: Iterable[str] = (),
    ignored_pending_status_contexts: Iterable[str] = (),
) -> PullRequestInfo:
    raw_state = str(data.get("state") or "OPEN").upper()
    if raw_state == "MERGED":
        state = PullRequestState.MERGED
    elif raw_state == "CLOSED":
        state = PullRequestState.CLOSED
    else:
        state = PullRequestState.OPEN

    merge_state = str(data.get("mergeStateStatus") or "CLEAN").upper()
    mergeable = merge_state not in {"CONFLICTING", "DIRTY"}
    checks_raw = data.get("statusCheckRollup")
    checks_list = checks_raw if isinstance(checks_raw, list) else None
    checks_status, checks_summary = _rollup_checks(
        checks_list,
        ignored_pending_status_contexts=ignored_pending_status_contexts,
    )

    merge_sha: str | None = None
    if state == PullRequestState.MERGED:
        merge_commit = data.get("mergeCommit")
        if isinstance(merge_commit, Mapping):
            oid = merge_commit.get("oid")
            if isinstance(oid, str) and oid.strip():
                merge_sha = oid.strip()
        elif isinstance(merge_commit, str) and merge_commit.strip():
            merge_sha = merge_commit.strip()

    bot_identities = tuple(bot_identities)
    reviews = data.get("latestReviews")
    if isinstance(reviews, Mapping):
        reviews = reviews.get("nodes")
    return PullRequestInfo(
        number=int(data["number"]),
        url=str(data.get("url") or ""),
        branch_name=str(data.get("headRefName") or ""),
        target_branch=str(data.get("baseRefName") or ""),
        head_sha=str(data.get("headRefOid") or ""),
        merge_sha=merge_sha,
        state=state,
        approval_time_floor=max(
            (
                stamp
                for item in (reviews if isinstance(reviews, list) else [])
                if isinstance(item, Mapping)
                and _is_pr_approved(
                    {**data, "latestReviews": [item]},
                    approval_policy=approval_policy,
                    bot_identities=bot_identities,
                )
                and (stamp := approval_time_floor(None, [item.get("submittedAt")])) is not None
            ),
            default=approval_time_floor(data.get("createdAt")),
        ),
        approved=_is_pr_approved(
            data,
            approval_policy=approval_policy,
            bot_identities=bot_identities,
        ),
        checks_status=checks_status,
        checks_summary=checks_summary,
        mergeable=mergeable,
    )


class GitHubCLIAdapter:
    """Thin typed wrapper over official `gh pr` commands with optional GitHub App Bot auth."""

    def __init__(
        self,
        repo_root: Path,
        *,
        gh_bin: str = "gh",
        git_bin: str = "git",
        push_branch: bool = True,
        token_provider: GitHubAppTokenProvider | None = None,
        runner_fn: SubprocessFn | None = None,
        repo_locks: GitRepoLocks | None = None,
        merge_retry_delays: tuple[float, ...] = (1.5, 3.0),
        timeout_sec: int = DEFAULT_GH_TIMEOUT_SEC,
        git_timeout_sec: int = DEFAULT_GIT_TIMEOUT_SEC,
        read_retry_attempts: int = DEFAULT_HTTP_RETRY_ATTEMPTS,
        read_retry_base_delay_sec: float = DEFAULT_HTTP_RETRY_BASE_DELAY_SEC,
        sleep_fn: Callable[[float], None] | None = None,
        approval_policy: ApprovalPolicyConfig | None = None,
        bot_identities: Iterable[str] = (),
        ignored_pending_status_contexts: Iterable[str] = (),
    ) -> None:
        self.repo_root = repo_root
        self.gh_bin = shutil.which(gh_bin) or gh_bin
        self.git_bin = shutil.which(git_bin) or git_bin
        self.push_branch = push_branch
        self.token_provider = token_provider
        self._runner_fn: SubprocessFn = runner_fn or subprocess.run
        self.repo_locks = repo_locks or GitRepoLocks()
        self.merge_retry_delays = tuple(merge_retry_delays)
        self.timeout_sec = timeout_sec
        self.git_timeout_sec = git_timeout_sec
        self.read_retry_attempts = max(1, int(read_retry_attempts))
        self.read_retry_base_delay_sec = max(0.0, float(read_retry_base_delay_sec))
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
        if self.token_provider is not None and self.token_provider.config.bot_name:
            names.append(self.token_provider.config.bot_name)
        return tuple(names)

    def _known_secrets(self) -> tuple[str, ...]:
        if self.token_provider is None:
            return ()
        cached = self.token_provider.get_cached_token()
        return (cached,) if cached else ()

    def _bot_env(self) -> dict[str, str]:
        assert self.token_provider is not None
        token = self.token_provider.get_token()
        host = urllib.parse.urlsplit(self.token_provider.config.api_base_url).hostname
        if host and host != "api.github.com" and not host.endswith(".ghe.com"):
            return {"GH_ENTERPRISE_TOKEN": token}
        return {"GH_TOKEN": token}

    def _build_gh_env(self, *, use_bot_token: bool) -> dict[str, str]:
        extra_env: dict[str, str] = {}
        strip_keys: set[str] = set()
        if self.token_provider is not None:
            if use_bot_token:
                extra_env = self._bot_env()
            strip_keys.update(_GH_TOKEN_KEYS - extra_env.keys())
        return build_host_subprocess_env(
            extra_allow=_GH_EXTRA_ENV_ALLOW,
            extra_env=extra_env,
            strip_keys=strip_keys,
            allow_ssh=False,
        )

    def _exec_gh(
        self,
        argv: list[str],
        *,
        check: bool = True,
        use_bot_token: bool = True,
        retry_transient: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        attempts = self.read_retry_attempts if retry_transient else 1
        last_proc: subprocess.CompletedProcess[str] | None = None

        for attempt in range(attempts):
            env = self._build_gh_env(use_bot_token=use_bot_token)
            try:
                proc = self._runner_fn(
                    argv,
                    cwd=self.repo_root,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_sec,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                if retry_transient and attempt + 1 < attempts:
                    delay = self.read_retry_base_delay_sec * (2**attempt)
                    if delay > 0:
                        self._sleep_fn(delay)
                    continue
                raise GitHostError(
                    f"Command timed out after {self.timeout_sec}s ({' '.join(argv[:3])})"
                ) from exc

            last_proc = proc
            if proc.returncode == 0:
                return proc

            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            if retry_transient and attempt + 1 < attempts and _is_transient_gh_error(detail):
                delay = self.read_retry_base_delay_sec * (2**attempt)
                if delay > 0:
                    self._sleep_fn(delay)
                continue
            break

        assert last_proc is not None
        if check and last_proc.returncode != 0:
            raw_detail = (
                last_proc.stderr.strip()
                or last_proc.stdout.strip()
                or f"exit {last_proc.returncode}"
            )
            detail = scrub_secrets(raw_detail, self._known_secrets())
            raise GitHostError(f"Command failed ({' '.join(argv[:3])}): {detail}")
        return last_proc

    def _run_git(
        self,
        args: list[str],
        *,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        extra_env: dict[str, str] = {}
        credential_helper: str | None = None
        if self.token_provider is not None:
            extra_env = self._bot_env()
            credential_helper = "!gh auth git-credential"
        return run_host_git(
            self.repo_root,
            args,
            git_bin=self.git_bin,
            runner_fn=self._runner_fn,
            extra_allow=_GH_EXTRA_ENV_ALLOW,
            extra_env=extra_env,
            strip_env_keys=_GH_TOKEN_KEYS - extra_env.keys()
            if self.token_provider is not None
            else (),
            credential_helper=credential_helper,
            allow_ssh=self.token_provider is None,
            secrets=self._known_secrets(),
            timeout_sec=self.git_timeout_sec,
            check=check,
        )

    def _fetch_pull_request_graphql(self, pr_number: int) -> dict[str, Any] | None:
        proc = self._exec_gh(
            [
                self.gh_bin,
                "api",
                "graphql",
                "-f",
                f"query={_PR_BY_NUMBER_GRAPHQL_QUERY}",
                "-F",
                "owner={owner}",
                "-F",
                "repo={repo}",
                "-F",
                f"number={pr_number}",
            ],
            check=True,
            use_bot_token=True,
            retry_transient=True,
        )
        try:
            payload = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise GitHostError(f"Invalid JSON from gh api graphql: {exc}") from exc

        if isinstance(payload, dict) and payload.get("errors"):
            raise GitHostError("Incomplete GitHub GraphQL response")
        data = payload.get("data") if isinstance(payload, dict) else None
        repo_obj = data.get("repository") if isinstance(data, dict) else None
        if not isinstance(repo_obj, Mapping) or "pullRequest" not in repo_obj:
            raise GitHostError(f"Unexpected GraphQL response viewing Pull Request #{pr_number}")
        pr_node = repo_obj.get("pullRequest")
        if pr_node is None:
            return None
        if not isinstance(pr_node, Mapping) or "number" not in pr_node:
            raise GitHostError(f"Unexpected GraphQL Pull Request node for #{pr_number}")
        return _normalize_graphql_pr_node(pr_node)

    def get_pull_request(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> PullRequestInfo | None:
        """Query `gh pr view <selector> --json ...` and parse normalized `PullRequestInfo`."""
        if pr_number is None:
            check_branch_arg(branch_name)
        selector = str(pr_number) if pr_number is not None else branch_name
        proc = self._exec_gh(
            [self.gh_bin, "pr", "view", selector, "--json", GH_PR_JSON_FIELDS],
            check=False,
            use_bot_token=True,
            retry_transient=True,
        )
        if proc.returncode != 0:
            err_lower = (proc.stderr or proc.stdout or "").lower()
            if (
                "no pull requests found" in err_lower
                or "could not resolve to a pullrequest" in err_lower
            ):
                return None
            detail = scrub_secrets(
                proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}",
                self._known_secrets(),
            )
            raise GitHostError(f"gh pr view failed for {selector!r}: {detail}")

        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise GitHostError(f"Invalid JSON from gh pr view: {exc}") from exc

        if not isinstance(payload, dict):
            raise GitHostError("Expected JSON object from gh pr view")
        if _needs_typed_review_hydration(payload):
            raw_number = payload.get("number")
            if isinstance(raw_number, int) and not isinstance(raw_number, bool) and raw_number > 0:
                hydrated = self._fetch_pull_request_graphql(raw_number)
                if hydrated is None:
                    return None
                payload = hydrated
        return _parse_gh_pr_payload(
            payload,
            approval_policy=self.approval_policy,
            bot_identities=self._effective_bot_identities(),
            ignored_pending_status_contexts=self.ignored_pending_status_contexts,
        )

    def _list_open_pull_requests_graphql(self, branch_prefix: str) -> list[PullRequestInfo]:
        results_by_num: dict[int, PullRequestInfo] = {}
        cursor: str | None = None
        seen_cursors: set[str] = set()

        for _ in range(_MAX_GRAPHQL_PAGES):
            cmd = [
                self.gh_bin,
                "api",
                "graphql",
                "-f",
                f"query={_OPEN_PRS_GRAPHQL_QUERY}",
                "-F",
                "owner={owner}",
                "-F",
                "repo={repo}",
            ]
            if cursor is not None:
                cmd.extend(["-f", f"endCursor={cursor}"])

            proc = self._exec_gh(
                cmd,
                check=True,
                use_bot_token=True,
                retry_transient=True,
            )
            try:
                payload = json.loads(proc.stdout or "{}")
            except json.JSONDecodeError as exc:
                raise GitHostError(f"Invalid JSON from gh api graphql: {exc}") from exc

            if isinstance(payload, dict) and payload.get("errors"):
                raise GitHostError("Incomplete GitHub GraphQL response")
            data = payload.get("data") if isinstance(payload, dict) else None
            repo_obj = data.get("repository") if isinstance(data, dict) else None
            prs_conn = repo_obj.get("pullRequests") if isinstance(repo_obj, dict) else None
            if not isinstance(prs_conn, dict):
                raise GitHostError("Unexpected GraphQL response listing open Pull Requests")

            nodes = prs_conn.get("nodes")
            if isinstance(nodes, list):
                for node in nodes:
                    if not isinstance(node, Mapping) or "number" not in node:
                        continue
                    pr = _parse_gh_pr_payload(
                        _normalize_graphql_pr_node(node),
                        approval_policy=self.approval_policy,
                        bot_identities=self._effective_bot_identities(),
                        ignored_pending_status_contexts=self.ignored_pending_status_contexts,
                    )
                    if pr.state != PullRequestState.OPEN:
                        continue
                    if branch_prefix and not pr.branch_name.startswith(branch_prefix):
                        continue
                    results_by_num[pr.number] = pr

            page_info = prs_conn.get("pageInfo")
            if not isinstance(page_info, dict) or not page_info.get("hasNextPage"):
                break
            next_cursor = page_info.get("endCursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                raise GitHostError("Invalid GitHub pagination cursor")
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        return sorted(results_by_num.values(), key=lambda item: item.number)

    def list_open_pull_requests(self, branch_prefix: str = "fc/") -> list[PullRequestInfo]:
        """List open GitHub Pull Requests whose head branch starts with `branch_prefix`."""
        proc = self._exec_gh(
            [
                self.gh_bin,
                "pr",
                "list",
                "--state",
                "open",
                "--limit",
                str(_OPEN_PR_PAGE_LIMIT),
                "--json",
                GH_PR_JSON_FIELDS,
            ],
            check=True,
            use_bot_token=True,
            retry_transient=True,
        )
        try:
            payload = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise GitHostError(f"Invalid JSON from gh pr list: {exc}") from exc

        if not isinstance(payload, list):
            raise GitHostError("Expected JSON array from gh pr list")

        if len(payload) >= _OPEN_PR_PAGE_LIMIT:
            return self._list_open_pull_requests_graphql(branch_prefix)

        matching_items = [
            item
            for item in payload
            if isinstance(item, dict)
            and str(item.get("state") or "OPEN").upper() == "OPEN"
            and (not branch_prefix or str(item.get("headRefName") or "").startswith(branch_prefix))
        ]
        if any(_needs_typed_review_hydration(item) for item in matching_items):
            return self._list_open_pull_requests_graphql(branch_prefix)

        results: list[PullRequestInfo] = []
        for item in matching_items:
            pr = _parse_gh_pr_payload(
                item,
                approval_policy=self.approval_policy,
                bot_identities=self._effective_bot_identities(),
                ignored_pending_status_contexts=self.ignored_pending_status_contexts,
            )
            results.append(pr)
        results.sort(key=lambda item: item.number)
        return results

    def set_commit_status(
        self,
        sha: str,
        state: str,
        context: str,
        description: str = "",
        target_url: str | None = None,
    ) -> None:
        """Publish a GitHub commit status via `gh api repos/{owner}/{repo}/statuses/{sha}`."""
        clean_sha = validate_commit_sha(sha)
        clean_context = context.strip()
        if not clean_context:
            raise GitHostError("Commit status context cannot be empty")

        state_map = {
            "success": "success",
            "passed": "success",
            "pass": "success",
            "failure": "failure",
            "failed": "failure",
            "fail": "failure",
            "error": "error",
            "pending": "pending",
            "running": "pending",
        }
        gh_state = state_map.get(state.strip().lower())
        if gh_state is None:
            raise GitHostError(
                f"Unsupported commit status state {state!r}; "
                "expected pending, success, failure, or error"
            )

        cmd = [
            self.gh_bin,
            "api",
            "--method",
            "POST",
            f"repos/{{owner}}/{{repo}}/statuses/{clean_sha}",
            "-f",
            f"state={gh_state}",
            "-f",
            f"context={clean_context}",
        ]
        if description:
            cmd.extend(["-f", f"description={description[:140]}"])
        if target_url:
            cmd.extend(["-f", f"target_url={target_url}"])
        self._exec_gh(cmd, check=True, use_bot_token=True, retry_transient=True)

    def get_failed_checks_log(
        self, *, pr_number: int, head_sha: str, max_bytes: int = 12288
    ) -> str:
        """Fetch bounded failed GitHub Actions logs for `pr_number`, failing safe to `""`."""
        if max_bytes <= 0:
            return ""
        try:
            proc = self._exec_gh(
                [
                    self.gh_bin,
                    "pr",
                    "view",
                    str(pr_number),
                    "--json",
                    "statusCheckRollup,headRefOid",
                ],
                check=False,
                use_bot_token=True,
                retry_transient=True,
            )
            if proc.returncode != 0:
                return ""
            payload = json.loads(proc.stdout)
            if not isinstance(payload, dict):
                return ""

            payload_head = str(payload.get("headRefOid") or "").strip()
            wanted_head = head_sha.strip()
            if (
                wanted_head
                and payload_head
                and not (
                    payload_head.startswith(wanted_head) or wanted_head.startswith(payload_head)
                )
            ):
                return ""

            checks_raw = payload.get("statusCheckRollup")
            checks_list = checks_raw if isinstance(checks_raw, list) else None
            run_ids = _extract_failed_action_run_ids(checks_list, max_runs=2)
            if not run_ids:
                return ""

            extra_secrets = self._known_secrets()
            fetched_logs: list[tuple[str, str]] = []
            for run_id in run_ids:
                log_proc = self._exec_gh(
                    [self.gh_bin, "run", "view", run_id, "--log-failed"],
                    check=False,
                    use_bot_token=True,
                    retry_transient=True,
                )
                if log_proc.returncode != 0:
                    continue
                raw_out = (log_proc.stdout or "").strip()
                if raw_out:
                    fetched_logs.append((run_id, raw_out))

            if not fetched_logs:
                return ""

            sep = "\n\n"
            sep_bytes = len(sep.encode("utf-8")) * (len(fetched_logs) - 1)
            available_total = max(0, max_bytes - sep_bytes)
            per_run_budget = available_total // len(fetched_logs)

            sections: list[str] = []
            for run_id, raw_out in fetched_logs:
                header = f"[GitHub Actions run {run_id} failed log]\n"
                header_bytes = len(header.encode("utf-8"))
                body_budget = per_run_budget - header_bytes
                if body_budget <= 0:
                    excerpt = bound_ci_log(
                        raw_out, max_bytes=per_run_budget, extra_secrets=extra_secrets
                    )
                    if excerpt:
                        sections.append(excerpt)
                else:
                    excerpt = bound_ci_log(
                        raw_out, max_bytes=body_budget, extra_secrets=extra_secrets
                    )
                    if excerpt:
                        sections.append(f"{header}{excerpt}")

            if not sections:
                return ""
            return truncate_utf8(sep.join(sections), max_bytes)
        except Exception:
            return ""

    def ensure_branch(self, *, branch_name: str, base_branch: str) -> str:
        """Atomically ensure remote `branch_name` exists from `base_branch` (race-safe)."""
        return ensure_remote_branch(
            repo_root=self.repo_root,
            branch_name=branch_name,
            base_branch=base_branch,
            push_branch=self.push_branch,
            repo_locks=self.repo_locks,
            run_git=self._run_git,
            secrets=self._known_secrets(),
        )

    def _edit_open_pr(
        self,
        *,
        pr_number: int,
        branch_name: str,
        target_branch: str,
        title: str,
        body: str,
    ) -> PullRequestInfo:
        self._exec_gh(
            [
                self.gh_bin,
                "pr",
                "edit",
                str(pr_number),
                "--base",
                target_branch,
                "--title",
                title,
                "--body",
                body,
            ],
            use_bot_token=True,
            retry_transient=True,
        )
        refreshed = self.get_pull_request(branch_name=branch_name, pr_number=pr_number)
        if refreshed is None:
            raise GitHostError(f"PR #{pr_number} disappeared after gh pr edit")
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
        """Push `branch_name` (when enabled) and create or update the GitHub Pull Request."""
        push_remote_branch(
            branch_name=branch_name,
            head_sha=head_sha,
            force_push=force_push,
            push_branch=self.push_branch and refresh_number is None,
            repo_locks=self.repo_locks,
            run_git=self._run_git,
        )

        title = f"{spec.id}: {spec.title}"
        existing = self.get_pull_request(branch_name=branch_name)
        if refresh_number is not None:
            check_refresh_target(existing, refresh_number, branch_name, target_branch, head_sha)
        if existing is not None and existing.state == PullRequestState.OPEN:
            return self._edit_open_pr(
                pr_number=existing.number,
                branch_name=branch_name,
                target_branch=target_branch,
                title=title,
                body=body,
            )

        create_proc = self._exec_gh(
            [
                self.gh_bin,
                "pr",
                "create",
                "--head",
                branch_name,
                "--base",
                target_branch,
                "--title",
                title,
                "--body",
                body,
            ],
            check=False,
            use_bot_token=True,
            retry_transient=True,
        )
        if create_proc.returncode != 0:
            raw_detail = (
                create_proc.stderr.strip()
                or create_proc.stdout.strip()
                or f"exit {create_proc.returncode}"
            )
            if _is_already_exists_pr_error(raw_detail):
                race_existing = self.get_pull_request(branch_name=branch_name)
                if race_existing is not None and race_existing.state == PullRequestState.OPEN:
                    return self._edit_open_pr(
                        pr_number=race_existing.number,
                        branch_name=branch_name,
                        target_branch=target_branch,
                        title=title,
                        body=body,
                    )
            detail = scrub_secrets(raw_detail, self._known_secrets())
            raise GitHostError(f"Command failed ({self.gh_bin} pr create): {detail}")

        created = self.get_pull_request(branch_name=branch_name)
        if created is None:
            raise GitHostError(f"PR for branch {branch_name!r} not visible after gh pr create")
        return created

    def post_comment(self, *, pr_number: int, body: str) -> None:
        """Post a comment on GitHub PR `pr_number` via `gh pr comment`."""
        self._exec_gh(
            [self.gh_bin, "pr", "comment", str(pr_number), "--body", body],
            use_bot_token=True,
        )

    def approve_pull_request(
        self, *, pr_number: int, approver: str = "engineer"
    ) -> PullRequestInfo:
        """Submit an approving review via `gh pr review --approve` using human credentials."""
        _ = approver
        # Deliberately omit Bot GH_TOKEN so human `gh` auth approves Bot-authored PRs
        self._exec_gh(
            [self.gh_bin, "pr", "review", str(pr_number), "--approve"],
            use_bot_token=False,
        )
        refreshed = self.get_pull_request(branch_name="", pr_number=pr_number)
        if refreshed is None:
            raise GitHostError(f"PR #{pr_number} not found after gh pr review --approve")
        return refreshed

    def _delete_remote_branch_best_effort(self, branch_name: str, head_sha: str) -> None:
        cleaned = branch_name.strip().removeprefix("refs/heads/")
        if not cleaned:
            return
        encoded = urllib.parse.quote(cleaned, safe="/")
        ref = self._exec_gh(
            [
                self.gh_bin,
                "api",
                f"repos/{{owner}}/{{repo}}/git/ref/heads/{encoded}",
                "--jq",
                ".object.sha",
            ],
            check=False,
            use_bot_token=True,
        )
        if ref.returncode or ref.stdout.strip() != head_sha:
            return
        self._exec_gh(
            [
                self.gh_bin,
                "api",
                "--method",
                "DELETE",
                f"repos/{{owner}}/{{repo}}/git/refs/heads/{encoded}",
            ],
            check=False,
            use_bot_token=True,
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
        """Merge `pr_number` remotely via `gh pr merge` without colliding with local worktrees."""
        if merge_strategy not in {MergeStrategy.SQUASH, MergeStrategy.MERGE, MergeStrategy.REBASE}:
            raise GitHostError(
                f"MergeStrategy.{merge_strategy.name} ({merge_strategy.value!r}) is not supported "
                "by GitHub; use 'squash', 'merge', or 'rebase'."
            )
        # Deliberately omit `--delete-branch` so `gh` never runs local `git branch -D` while a
        # linked worktree still holds the PR head branch; delete the remote ref via API instead.
        if merge_strategy == MergeStrategy.MERGE:
            merge_cmd = [
                self.gh_bin,
                "pr",
                "merge",
                str(pr_number),
                "--merge",
                "--subject",
                commit_title,
            ]
        elif merge_strategy == MergeStrategy.REBASE:
            merge_cmd = [
                self.gh_bin,
                "pr",
                "merge",
                str(pr_number),
                "--rebase",
            ]
        else:
            merge_cmd = [
                self.gh_bin,
                "pr",
                "merge",
                str(pr_number),
                "--squash",
                "--subject",
                commit_title,
            ]

        if expected_head_sha is not None:
            merge_cmd.extend(["--match-head-commit", expected_head_sha])
        with self.repo_locks.merge_branch(target_branch):
            max_attempts = len(self.merge_retry_delays) + 1
            for attempt in range(max_attempts):
                try:
                    self._exec_gh(merge_cmd, use_bot_token=True)
                    break
                except GitHostError as exc:
                    if attempt < len(self.merge_retry_delays) and _is_transient_merge_error(
                        str(exc)
                    ):
                        delay = self.merge_retry_delays[attempt]
                        if delay > 0:
                            self._sleep_fn(delay)
                        continue
                    raise

            view_proc = self._exec_gh(
                [
                    self.gh_bin,
                    "pr",
                    "view",
                    str(pr_number),
                    "--json",
                    "state,mergeCommit,headRefOid,headRefName,isCrossRepository,baseRefName",
                ],
                use_bot_token=True,
                retry_transient=True,
            )
            try:
                payload = json.loads(view_proc.stdout)
            except json.JSONDecodeError as exc:
                raise GitHostError(f"Invalid JSON from gh pr view mergeCommit: {exc}") from exc

            if not isinstance(payload, dict) or payload.get("state") != "MERGED":
                raise GitHostError(
                    f"PR #{pr_number} queued or not yet merged; refusing to finalize"
                )
            head_branch = str(payload.get("headRefName") or "").strip()
            head_sha = str(payload.get("headRefOid") or "").strip()
            if payload.get("baseRefName", target_branch) != target_branch or (
                expected_head_sha is not None and head_sha != expected_head_sha
            ):
                raise GitHostError(f"PR #{pr_number} merged with unexpected target or head")
            if (
                delete_source_branch
                and payload.get("isCrossRepository") is False
                and head_branch
                and head_sha
                and head_branch != target_branch
            ):
                with contextlib.suppress(GitHostError):
                    self._delete_remote_branch_best_effort(head_branch, head_sha)
            # Best-effort refresh of origin/<target_branch> so next Spec branches from merged tip
            if self.push_branch and target_branch:
                with contextlib.suppress(GitHostError), self.repo_locks.git_admin():
                    self._run_git(["fetch", "origin", target_branch], check=False)

            merge_commit = payload.get("mergeCommit") if isinstance(payload, dict) else None
            if isinstance(merge_commit, dict) and merge_commit.get("oid"):
                return str(merge_commit["oid"])
            return "merged"
