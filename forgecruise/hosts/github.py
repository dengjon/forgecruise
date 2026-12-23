"""Typed `GitHubCLIAdapter` wrapping `gh pr` commands and auto-refreshing GitHub App auth."""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from forgecruise.config import (
    ENV_GITHUB_APP_PRIVATE_KEY,
    ENV_GITHUB_APP_PRIVATE_KEY_B64,
    ENV_GITHUB_APP_PRIVATE_KEY_PATH,
    GitHubAppConfig,
)
from forgecruise.models import (
    CheckStatus,
    MergeStrategy,
    PullRequestInfo,
    PullRequestState,
    SpecContract,
)
from forgecruise.workspace import GitRepoLocks

SubprocessFn = Callable[..., subprocess.CompletedProcess[str]]
SignFn = Callable[[bytes, Path], bytes]
HttpPostFn = Callable[[str, dict[str, str]], dict[str, Any]]
HttpGetFn = Callable[[str, dict[str, str]], dict[str, Any]]

_PEM_BEGIN_RE = re.compile(r"-{5}BEGIN [A-Z0-9 ]*PRIVATE KEY-{5}")
_PEM_END_RE = re.compile(r"-{5}END [A-Z0-9 ]*PRIVATE KEY-{5}")
_ACTIONS_RUN_ID_RE = re.compile(r"/actions/runs/(\d+)")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_SECRET_TOKEN_RE = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,}|Bearer\s+[A-Za-z0-9._\-]{10,})"
)
_CI_SECTION_ANCHOR_RE = re.compile(
    r"(?:={3,}\s*(?:FAILURES|ERRORS)\s*={3,}|short test summary info)",
    re.IGNORECASE,
)
_CI_SECTION_BOUNDARY_RE = re.compile(r"={3,}\s*[A-Za-z0-9 _-]+\s*={3,}")
_CI_TRACEBACK_ANCHOR_RE = re.compile(r"Traceback \(most recent call last\):")
_CI_LINE_ANCHOR_RE = re.compile(r"(?:(?:^|[\s\t])FAILED\s+|##\[error\])")

GH_PR_JSON_FIELDS = (
    "number,url,headRefName,baseRefName,headRefOid,state,"
    "reviewDecision,latestReviews,mergeStateStatus,statusCheckRollup"
)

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


def _is_transient_merge_error(detail: str) -> bool:
    lowered = detail.lower()
    if any(marker in lowered for marker in _GENUINE_MERGE_CONFLICT_MARKERS):
        return False
    return any(marker in lowered for marker in _TRANSIENT_MERGE_ERROR_MARKERS)


class GitHostError(RuntimeError):
    """Raised when `gh`, GitHub App token minting, or remote Git operations fail."""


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
    proc = subprocess.run(
        [openssl_bin, "dgst", "-sha256", "-sign", str(key_path)],
        input=signing_input,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip() or f"exit {proc.returncode}"
        raise GitHostError(f"Failed to sign GitHub App JWT with {key_path}: {detail}")
    return proc.stdout


def _default_http_post(url: str, headers: dict[str, str]) -> dict[str, Any]:
    req = urllib.request.Request(url, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload: Any = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise GitHostError(f"GitHub App token request failed (HTTP {exc.code}): {body}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise GitHostError(f"GitHub App token request failed: {exc}") from exc

    if not isinstance(payload, dict):
        raise GitHostError("Expected JSON object from GitHub App access_tokens endpoint")
    return payload


def _default_http_get(url: str, headers: dict[str, str]) -> dict[str, Any]:
    req = urllib.request.Request(url, method="GET", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload: Any = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise GitHostError(f"GitHub App API GET failed (HTTP {exc.code}): {body}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise GitHostError(f"GitHub App API GET failed: {exc}") from exc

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


def _truncate_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0 or not text:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _tail_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0 or not text:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    tail_bytes = encoded[-max_bytes:]
    start = 0
    while start < len(tail_bytes) and (tail_bytes[start] & 0xC0) == 0x80:
        start += 1
    decoded = tail_bytes[start:].decode("utf-8", errors="ignore")
    nl_pos = decoded.find("\n")
    if 0 <= nl_pos < len(decoded) // 4 and nl_pos + 1 < len(decoded):
        return decoded[nl_pos + 1 :]
    return decoded


def _redact_ci_log(raw_log: str, *, extra_secrets: tuple[str, ...] = ()) -> str:
    cleaned = _ANSI_ESCAPE_RE.sub("", raw_log).replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _SECRET_TOKEN_RE.sub("[REDACTED]", cleaned)
    for secret in extra_secrets:
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def _bound_ci_log(raw_log: str, *, max_bytes: int, extra_secrets: tuple[str, ...] = ()) -> str:
    """Build a deterministic UTF-8 byte-bounded excerpt prioritizing failures and tail context."""
    if max_bytes <= 0:
        return ""
    cleaned = _redact_ci_log(raw_log, extra_secrets=extra_secrets).strip()
    if not cleaned:
        return ""
    if len(cleaned.encode("utf-8")) <= max_bytes:
        return cleaned

    lines = cleaned.splitlines()
    ranges: list[tuple[int, int]] = []
    total_lines = len(lines)
    for idx, line in enumerate(lines):
        if _CI_SECTION_ANCHOR_RE.search(line):
            end = min(total_lines, idx + 80)
            for scan in range(idx + 1, end):
                if _CI_SECTION_BOUNDARY_RE.search(lines[scan]) and not _CI_SECTION_ANCHOR_RE.search(
                    lines[scan]
                ):
                    end = scan
                    break
            ranges.append((idx, end))
        elif _CI_TRACEBACK_ANCHOR_RE.search(line):
            ranges.append((max(0, idx - 1), min(total_lines, idx + 30)))
        elif _CI_LINE_ANCHOR_RE.search(line):
            ranges.append((max(0, idx - 2), min(total_lines, idx + 5)))

    if not ranges:
        marker = "... [truncated]\n"
        marker_len = len(marker.encode("utf-8"))
        if max_bytes > marker_len:
            return marker + _tail_utf8(cleaned, max_bytes - marker_len)
        return _tail_utf8(cleaned, max_bytes)

    ranges.sort()
    merged: list[tuple[int, int]] = []
    for start, end in ranges:
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))

    focused_blocks = ["\n".join(lines[start:end]) for start, end in merged]
    focused_text = "\n...\n".join(focused_blocks)
    covers_end = merged[-1][1] >= total_lines

    if covers_end and len(focused_text.encode("utf-8")) <= max_bytes:
        return focused_text

    tail_sep = "\n--- [tail] ---\n"
    tail_sep_bytes = len(tail_sep.encode("utf-8"))
    if max_bytes <= tail_sep_bytes + 32:
        return _truncate_utf8(focused_text, max_bytes)

    tail_budget = min(max(max_bytes // 3, 256), max_bytes - tail_sep_bytes - 32)
    focused_budget = max_bytes - tail_budget - tail_sep_bytes
    focused_part = _truncate_utf8(focused_text, focused_budget).rstrip()
    remaining_for_tail = max_bytes - len(focused_part.encode("utf-8")) - tail_sep_bytes
    tail_part = _tail_utf8(cleaned, max(0, remaining_for_tail)).strip()

    if not tail_part or focused_part.endswith(tail_part):
        return _truncate_utf8(focused_part, max_bytes)
    if not focused_part:
        return _truncate_utf8(tail_part, max_bytes)
    return _truncate_utf8(f"{focused_part}{tail_sep}{tail_part}", max_bytes)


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
        if not (conclusion in FAILED_CHECK_CONCLUSIONS or state in {"ERROR", "FAILURE"}):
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


def _rollup_checks(items: list[dict[str, Any]] | None) -> tuple[CheckStatus, str]:
    if not items:
        return CheckStatus.PASSED, "No status checks configured"

    failed_names: list[str] = []
    pending_names: list[str] = []

    for item in items:
        name = str(item.get("name") or item.get("context") or "check")
        status = str(item.get("status") or "").upper()
        state = str(item.get("state") or "").upper()
        conclusion = str(item.get("conclusion") or "").upper()

        if conclusion in FAILED_CHECK_CONCLUSIONS or state in {"ERROR", "FAILURE"}:
            failed_names.append(name)
        elif (status and status != "COMPLETED") or state == "PENDING":
            pending_names.append(name)

    if failed_names:
        return CheckStatus.FAILED, f"Failed checks: {', '.join(failed_names)}"
    if pending_names:
        return CheckStatus.PENDING, f"Pending checks: {', '.join(pending_names)}"
    return CheckStatus.PASSED, f"{len(items)} check(s) green"


def _is_pr_approved(data: dict[str, Any]) -> bool:
    review_decision = str(data.get("reviewDecision") or "").strip().upper()
    if review_decision == "APPROVED":
        return True
    if review_decision in {"CHANGES_REQUESTED", "REVIEW_REQUIRED"}:
        return False
    if review_decision != "":
        return False

    raw_reviews = data.get("latestReviews")
    if not isinstance(raw_reviews, list):
        return False

    has_approval = False
    for review in raw_reviews:
        if not isinstance(review, dict):
            continue
        review_state = str(review.get("state") or "").strip().upper()
        if review_state == "CHANGES_REQUESTED":
            return False
        if review_state == "APPROVED":
            has_approval = True
    return has_approval


def _parse_gh_pr_payload(data: dict[str, Any]) -> PullRequestInfo:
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
    checks_status, checks_summary = _rollup_checks(checks_list)

    return PullRequestInfo(
        number=int(data["number"]),
        url=str(data.get("url") or ""),
        branch_name=str(data.get("headRefName") or ""),
        target_branch=str(data.get("baseRefName") or ""),
        head_sha=str(data.get("headRefOid") or ""),
        state=state,
        approved=_is_pr_approved(data),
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
    ) -> None:
        self.repo_root = repo_root
        self.gh_bin = shutil.which(gh_bin) or gh_bin
        self.git_bin = shutil.which(git_bin) or git_bin
        self.push_branch = push_branch
        self.token_provider = token_provider
        self._runner_fn: SubprocessFn = runner_fn or subprocess.run
        self.repo_locks = repo_locks or GitRepoLocks()
        self.merge_retry_delays = tuple(merge_retry_delays)

    def _build_env(self, *, use_bot_token: bool) -> dict[str, str] | None:
        if self.token_provider is None:
            return None
        env = dict(os.environ)
        env.pop(ENV_GITHUB_APP_PRIVATE_KEY, None)
        env.pop(ENV_GITHUB_APP_PRIVATE_KEY_B64, None)
        env.pop(ENV_GITHUB_APP_PRIVATE_KEY_PATH, None)
        env["GIT_TERMINAL_PROMPT"] = "0"
        if use_bot_token:
            env["GH_TOKEN"] = self.token_provider.get_token()
        return env

    def _exec(
        self,
        argv: list[str],
        *,
        check: bool = True,
        use_bot_token: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        env = self._build_env(use_bot_token=use_bot_token)
        kwargs: dict[str, Any] = {
            "cwd": self.repo_root,
            "capture_output": True,
            "text": True,
            "check": False,
        }
        if env is not None:
            kwargs["env"] = env
        proc = self._runner_fn(argv, **kwargs)
        if check and proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise GitHostError(f"Command failed ({' '.join(argv[:3])}): {detail}")
        return proc

    def _git_remote_prefix(self) -> list[str]:
        prefix = [self.git_bin, "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0"]
        if self.token_provider is not None:
            prefix.extend(["-c", "credential.helper=!gh auth git-credential"])
        return prefix

    def get_pull_request(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> PullRequestInfo | None:
        """Query `gh pr view <selector> --json ...` and parse normalized `PullRequestInfo`."""
        selector = str(pr_number) if pr_number is not None else branch_name
        proc = self._exec(
            [self.gh_bin, "pr", "view", selector, "--json", GH_PR_JSON_FIELDS],
            check=False,
            use_bot_token=True,
        )
        if proc.returncode != 0:
            err_lower = (proc.stderr or proc.stdout or "").lower()
            if "no pull requests found" in err_lower or "could not resolve" in err_lower:
                return None
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise GitHostError(f"gh pr view failed for {selector!r}: {detail}")

        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise GitHostError(f"Invalid JSON from gh pr view: {exc}") from exc

        if not isinstance(payload, dict):
            raise GitHostError("Expected JSON object from gh pr view")
        return _parse_gh_pr_payload(payload)

    def list_open_pull_requests(self, branch_prefix: str = "fc/") -> list[PullRequestInfo]:
        """List open GitHub Pull Requests whose head branch starts with `branch_prefix`."""
        proc = self._exec(
            [
                self.gh_bin,
                "pr",
                "list",
                "--state",
                "open",
                "--limit",
                "100",
                "--json",
                GH_PR_JSON_FIELDS,
            ],
            check=True,
            use_bot_token=True,
        )
        try:
            payload = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise GitHostError(f"Invalid JSON from gh pr list: {exc}") from exc

        if not isinstance(payload, list):
            raise GitHostError("Expected JSON array from gh pr list")

        results: list[PullRequestInfo] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            pr = _parse_gh_pr_payload(item)
            if pr.state != PullRequestState.OPEN:
                continue
            if branch_prefix and not pr.branch_name.startswith(branch_prefix):
                continue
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
        clean_sha = sha.strip()
        clean_context = context.strip()
        if not clean_sha:
            raise GitHostError("Commit SHA cannot be empty when setting commit status")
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
        self._exec(cmd, check=True, use_bot_token=True)

    def get_failed_checks_log(
        self, *, pr_number: int, head_sha: str, max_bytes: int = 12288
    ) -> str:
        """Fetch bounded failed GitHub Actions logs for `pr_number`, failing safe to `""`."""
        if max_bytes <= 0:
            return ""
        try:
            proc = self._exec(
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

            extra_secrets: tuple[str, ...] = ()
            if self.token_provider is not None:
                cached_token = self.token_provider.get_cached_token()
                if cached_token:
                    extra_secrets = (cached_token,)

            fetched_logs: list[tuple[str, str]] = []
            for run_id in run_ids:
                log_proc = self._exec(
                    [self.gh_bin, "run", "view", run_id, "--log-failed"],
                    check=False,
                    use_bot_token=True,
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
                    excerpt = _bound_ci_log(
                        raw_out, max_bytes=per_run_budget, extra_secrets=extra_secrets
                    )
                    if excerpt:
                        sections.append(excerpt)
                else:
                    excerpt = _bound_ci_log(
                        raw_out, max_bytes=body_budget, extra_secrets=extra_secrets
                    )
                    if excerpt:
                        sections.append(f"{header}{excerpt}")

            if not sections:
                return ""
            return _truncate_utf8(sep.join(sections), max_bytes)
        except Exception:
            return ""

    def ensure_branch(self, *, branch_name: str, base_branch: str) -> str:
        """Atomically ensure remote `branch_name` exists from `base_branch` (race-safe)."""
        with self.repo_locks.git_admin():
            existing = self._exec(
                [
                    *self._git_remote_prefix(),
                    "rev-parse",
                    "--verify",
                    f"refs/remotes/origin/{branch_name}",
                ],
                check=False,
                use_bot_token=True,
            )
            if existing.returncode == 0 and existing.stdout.strip():
                return existing.stdout.strip()

            base_sha: str | None = None
            for ref in (f"refs/remotes/origin/{base_branch}", f"refs/heads/{base_branch}"):
                proc = self._exec(
                    [*self._git_remote_prefix(), "rev-parse", "--verify", ref],
                    check=False,
                    use_bot_token=True,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    base_sha = proc.stdout.strip()
                    break

            if base_sha is None and self.push_branch:
                self._exec(
                    [*self._git_remote_prefix(), "fetch", "origin", base_branch],
                    check=False,
                    use_bot_token=True,
                )
                proc = self._exec(
                    [
                        *self._git_remote_prefix(),
                        "rev-parse",
                        "--verify",
                        f"refs/remotes/origin/{base_branch}",
                    ],
                    check=False,
                    use_bot_token=True,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    base_sha = proc.stdout.strip()

            if base_sha is None:
                raise GitHostError(f"Base branch {base_branch!r} not found in {self.repo_root}")

            if not self.push_branch:
                self._exec(
                    [*self._git_remote_prefix(), "branch", branch_name, base_sha],
                    check=False,
                    use_bot_token=True,
                )
                return base_sha

            push_proc = self._exec(
                [
                    *self._git_remote_prefix(),
                    "push",
                    "origin",
                    f"{base_sha}:refs/heads/{branch_name}",
                ],
                check=False,
                use_bot_token=True,
            )
            fetch_proc = self._exec(
                [*self._git_remote_prefix(), "fetch", "origin", branch_name],
                check=False,
                use_bot_token=True,
            )
            ref_proc = self._exec(
                [
                    *self._git_remote_prefix(),
                    "rev-parse",
                    "--verify",
                    f"refs/remotes/origin/{branch_name}",
                ],
                check=False,
                use_bot_token=True,
            )
            if push_proc.returncode != 0:
                if (
                    fetch_proc.returncode == 0
                    and ref_proc.returncode == 0
                    and ref_proc.stdout.strip()
                ):
                    return ref_proc.stdout.strip()
                detail = (
                    push_proc.stderr.strip()
                    or push_proc.stdout.strip()
                    or f"exit {push_proc.returncode}"
                )
                raise GitHostError(
                    f"Failed to provision remote branch {branch_name!r} "
                    f"from {base_branch!r}: {detail}"
                )

            if ref_proc.returncode == 0 and ref_proc.stdout.strip():
                return ref_proc.stdout.strip()
            return base_sha

    def ensure_pull_request(
        self,
        *,
        spec: SpecContract,
        branch_name: str,
        target_branch: str,
        head_sha: str,
        body: str,
        force_push: bool = True,
    ) -> PullRequestInfo:
        """Push `branch_name` (when enabled) and create or update the GitHub Pull Request."""
        if self.push_branch:
            if force_push:
                self._exec(
                    [
                        *self._git_remote_prefix(),
                        "push",
                        "--force-with-lease",
                        "origin",
                        branch_name,
                    ],
                    use_bot_token=True,
                )
            else:
                remote_proc = self._exec(
                    [
                        *self._git_remote_prefix(),
                        "rev-parse",
                        "--verify",
                        f"refs/remotes/origin/{branch_name}",
                    ],
                    check=False,
                    use_bot_token=True,
                )
                remote_sha = remote_proc.stdout.strip() if remote_proc.returncode == 0 else ""
                if not head_sha or remote_sha != head_sha:
                    self._exec(
                        [
                            *self._git_remote_prefix(),
                            "push",
                            "origin",
                            branch_name,
                        ],
                        use_bot_token=True,
                    )

        title = f"{spec.id}: {spec.title}"
        existing = self.get_pull_request(branch_name=branch_name)
        if existing is not None and existing.state == PullRequestState.OPEN:
            self._exec(
                [
                    self.gh_bin,
                    "pr",
                    "edit",
                    str(existing.number),
                    "--title",
                    title,
                    "--body",
                    body,
                ],
                use_bot_token=True,
            )
            refreshed = self.get_pull_request(branch_name=branch_name, pr_number=existing.number)
            if refreshed is None:
                raise GitHostError(f"PR #{existing.number} disappeared after gh pr edit")
            return refreshed

        self._exec(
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
            use_bot_token=True,
        )
        created = self.get_pull_request(branch_name=branch_name)
        if created is None:
            raise GitHostError(f"PR for branch {branch_name!r} not visible after gh pr create")
        return created

    def post_comment(self, *, pr_number: int, body: str) -> None:
        """Post a comment on GitHub PR `pr_number` via `gh pr comment`."""
        self._exec(
            [self.gh_bin, "pr", "comment", str(pr_number), "--body", body],
            use_bot_token=True,
        )

    def approve_pull_request(
        self, *, pr_number: int, approver: str = "engineer"
    ) -> PullRequestInfo:
        """Submit an approving review via `gh pr review --approve` using human credentials."""
        _ = approver
        # Deliberately omit Bot GH_TOKEN so human `gh` auth approves Bot-authored PRs
        self._exec(
            [self.gh_bin, "pr", "review", str(pr_number), "--approve"],
            use_bot_token=False,
        )
        refreshed = self.get_pull_request(branch_name="", pr_number=pr_number)
        if refreshed is None:
            raise GitHostError(f"PR #{pr_number} not found after gh pr review --approve")
        return refreshed

    def merge_pull_request(
        self,
        *,
        pr_number: int,
        target_branch: str,
        commit_title: str,
        merge_strategy: MergeStrategy = MergeStrategy.SQUASH,
    ) -> str:
        """Merge `pr_number` via `gh pr merge` (`squash`/`merge`/`rebase`) and refresh base ref."""
        if merge_strategy == MergeStrategy.MERGE:
            merge_cmd = [
                self.gh_bin,
                "pr",
                "merge",
                str(pr_number),
                "--merge",
                "--delete-branch",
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
                "--delete-branch",
            ]
        else:
            merge_cmd = [
                self.gh_bin,
                "pr",
                "merge",
                str(pr_number),
                "--squash",
                "--delete-branch",
                "--subject",
                commit_title,
            ]

        with self.repo_locks.merge_branch(target_branch):
            max_attempts = len(self.merge_retry_delays) + 1
            for attempt in range(max_attempts):
                try:
                    self._exec(merge_cmd, use_bot_token=True)
                    break
                except GitHostError as exc:
                    if attempt < len(self.merge_retry_delays) and _is_transient_merge_error(
                        str(exc)
                    ):
                        delay = self.merge_retry_delays[attempt]
                        if delay > 0:
                            time.sleep(delay)
                        continue
                    raise

            view_proc = self._exec(
                [self.gh_bin, "pr", "view", str(pr_number), "--json", "mergeCommit"],
                use_bot_token=True,
            )
            try:
                payload = json.loads(view_proc.stdout)
            except json.JSONDecodeError as exc:
                raise GitHostError(f"Invalid JSON from gh pr view mergeCommit: {exc}") from exc

            # Best-effort refresh of origin/<target_branch> so next Spec branches from merged tip
            if self.push_branch and target_branch:
                with self.repo_locks.git_admin():
                    self._exec(
                        [*self._git_remote_prefix(), "fetch", "origin", target_branch],
                        check=False,
                        use_bot_token=True,
                    )

            merge_commit = payload.get("mergeCommit") if isinstance(payload, dict) else None
            if isinstance(merge_commit, dict) and merge_commit.get("oid"):
                return str(merge_commit["oid"])
            return "merged"
