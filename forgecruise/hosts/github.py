"""Typed `GitHubCLIAdapter` and GitHub App bot installation-token authentication."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from forgecruise.config import GitHubAppConfig
from forgecruise.models import CheckStatus, PullRequestInfo, PullRequestState, SpecContract

SubprocessFn = Callable[..., subprocess.CompletedProcess[str]]
SignFn = Callable[[bytes], bytes]
UrlopenFn = Callable[..., Any]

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

ENV_GITHUB_APP_ID = "FORGECRUISE_GITHUB_APP_ID"
ENV_GITHUB_APP_INSTALLATION_ID = "FORGECRUISE_GITHUB_APP_INSTALLATION_ID"
ENV_GITHUB_APP_PRIVATE_KEY_PATH = "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_PATH"
ENV_GITHUB_APP_PRIVATE_KEY = "FORGECRUISE_GITHUB_APP_PRIVATE_KEY"


class GitHostError(RuntimeError):
    """Raised when `gh`, GitHub App token minting, or remote Git push/merge fails."""


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class GitHubAppTokenProvider:
    """Mints and caches short-lived GitHub App installation access tokens via RS256 JWT."""

    def __init__(
        self,
        *,
        app_id: str,
        installation_id: str,
        private_key_path: Path | None = None,
        private_key_pem: str | None = None,
        api_base_url: str = "https://api.github.com",
        openssl_bin: str = "openssl",
        sign_fn: SignFn | None = None,
        urlopen_fn: UrlopenFn | None = None,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        self.app_id = app_id.strip()
        self.installation_id = installation_id.strip()
        self.private_key_path = private_key_path.expanduser() if private_key_path else None
        self._private_key_pem = private_key_pem
        self.api_base_url = api_base_url.rstrip("/")
        self.openssl_bin = shutil.which(openssl_bin) or openssl_bin
        self._sign_fn = sign_fn
        self._urlopen_fn: UrlopenFn = urlopen_fn or urllib.request.urlopen
        self._clock_fn: Callable[[], float] = clock_fn or time.time
        self._cached_token: str | None = None
        self._cached_expires_at: float = 0.0

        if not self.app_id or not self.installation_id:
            raise GitHostError("GitHub App requires both app_id and installation_id.")
        if self._sign_fn is None and self.private_key_path is None and not self._private_key_pem:
            raise GitHostError(
                "GitHub App requires either private_key_path or FORGECRUISE_GITHUB_APP_PRIVATE_KEY."
            )

    def _sign_rs256(self, signing_input: bytes) -> bytes:
        if self._sign_fn is not None:
            return self._sign_fn(signing_input)

        temp_key: Path | None = None
        try:
            if self._private_key_pem:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    suffix=".pem",
                    delete=False,
                ) as tmp:
                    os.chmod(tmp.name, 0o600)
                    tmp.write(self._private_key_pem)
                    temp_key = Path(tmp.name)
                key_file = temp_key
            else:
                assert self.private_key_path is not None
                key_file = self.private_key_path
                if not key_file.is_file():
                    raise GitHostError(f"GitHub App private key file not found: {key_file}")

            proc = subprocess.run(
                [self.openssl_bin, "dgst", "-sha256", "-sign", str(key_file)],
                input=signing_input,
                capture_output=True,
                check=False,
            )
            if proc.returncode != 0:
                detail = proc.stderr.decode("utf-8", errors="replace").strip() or "openssl failed"
                raise GitHostError(f"Failed to sign GitHub App JWT with openssl: {detail}")
            return proc.stdout
        finally:
            if temp_key is not None and temp_key.exists():
                temp_key.unlink(missing_ok=True)

    def create_jwt(self) -> str:
        """Build a short-lived RS256 JWT identifying the GitHub App."""
        now = int(self._clock_fn())
        header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
        payload = _b64url(
            json.dumps(
                {"iat": now - 60, "exp": now + 540, "iss": self.app_id},
                separators=(",", ":"),
            ).encode()
        )
        signing_input = f"{header}.{payload}".encode("ascii")
        signature = self._sign_rs256(signing_input)
        return f"{header}.{payload}.{_b64url(signature)}"

    def get_token(self, *, force_refresh: bool = False) -> str:
        """Return a valid GitHub App installation access token, refreshing before expiry."""
        now = self._clock_fn()
        if (
            not force_refresh
            and self._cached_token is not None
            and now < self._cached_expires_at - 60.0
        ):
            return self._cached_token

        jwt_token = self.create_jwt()
        url = f"{self.api_base_url}/app/installations/{self.installation_id}/access_tokens"
        request = urllib.request.Request(
            url,
            method="POST",
            headers={
                "Authorization": f"Bearer {jwt_token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "forgecruise",
            },
        )
        try:
            with self._urlopen_fn(request, timeout=15) as response:
                raw_body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()[:240]
            raise GitHostError(
                f"GitHub App token exchange failed (HTTP {exc.code}): {detail}"
            ) from exc
        except Exception as exc:
            raise GitHostError(f"GitHub App token exchange failed: {exc}") from exc

        try:
            payload = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            raise GitHostError(f"Invalid JSON from GitHub App token endpoint: {exc}") from exc

        token = payload.get("token") if isinstance(payload, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise GitHostError("GitHub App token endpoint did not return an installation token.")

        expires_at_raw = payload.get("expires_at")
        expires_ts = now + 3300.0
        if isinstance(expires_at_raw, str) and expires_at_raw.strip():
            try:
                parsed = datetime.fromisoformat(expires_at_raw.replace("Z", "+00:00"))
                expires_ts = parsed.timestamp()
            except ValueError:
                expires_ts = now + 3300.0

        self._cached_token = token
        self._cached_expires_at = expires_ts
        return token


def resolve_github_app_provider(
    *,
    github_app: GitHubAppConfig | None = None,
    repo_root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> GitHubAppTokenProvider | None:
    """Resolve optional GitHub App bot credentials from env vars and `.forgecruise/config.yaml`."""
    source = os.environ if env is None else env
    app_id = source.get(ENV_GITHUB_APP_ID) or (github_app.app_id if github_app else None) or ""
    installation_id = (
        source.get(ENV_GITHUB_APP_INSTALLATION_ID)
        or (github_app.installation_id if github_app else None)
        or ""
    )
    raw_key_path = (
        source.get(ENV_GITHUB_APP_PRIVATE_KEY_PATH)
        or (github_app.private_key_path if github_app else None)
        or ""
    )
    raw_key_pem = source.get(ENV_GITHUB_APP_PRIVATE_KEY) or ""

    app_id = app_id.strip()
    installation_id = installation_id.strip()
    raw_key_path = raw_key_path.strip()
    raw_key_pem = raw_key_pem.strip()

    if not any((app_id, installation_id, raw_key_path, raw_key_pem)):
        return None

    missing: list[str] = []
    if not app_id:
        missing.append("app_id / FORGECRUISE_GITHUB_APP_ID")
    if not installation_id:
        missing.append("installation_id / FORGECRUISE_GITHUB_APP_INSTALLATION_ID")
    if not raw_key_path and not raw_key_pem:
        missing.append("private_key_path / FORGECRUISE_GITHUB_APP_PRIVATE_KEY_PATH")
    if missing:
        raise GitHostError(
            f"Incomplete GitHub App bot configuration; missing: {', '.join(missing)}"
        )

    resolved_path: Path | None = None
    if raw_key_path:
        candidate = Path(raw_key_path).expanduser()
        if not candidate.is_absolute() and repo_root is not None:
            candidate = (repo_root / candidate).resolve()
        resolved_path = candidate

    return GitHubAppTokenProvider(
        app_id=app_id,
        installation_id=installation_id,
        private_key_path=resolved_path,
        private_key_pem=raw_key_pem or None,
    )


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


def _resolve_pr_approved(data: dict[str, Any]) -> bool:
    review_decision = str(data.get("reviewDecision") or "").upper()
    if review_decision == "APPROVED":
        return True
    if review_decision in {"CHANGES_REQUESTED", "REVIEW_REQUIRED"}:
        return False

    latest_reviews = data.get("latestReviews")
    if isinstance(latest_reviews, list):
        states = [
            str(item.get("state") or "").upper()
            for item in latest_reviews
            if isinstance(item, dict)
        ]
        if "CHANGES_REQUESTED" in states:
            return False
        if "APPROVED" in states:
            return True
    return False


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
        approved=_resolve_pr_approved(data),
        checks_status=checks_status,
        checks_summary=checks_summary,
        mergeable=mergeable,
    )


class GitHubCLIAdapter:
    """Thin typed wrapper over official `gh pr` commands with optional GitHub App bot auth."""

    def __init__(
        self,
        repo_root: Path,
        *,
        gh_bin: str = "gh",
        git_bin: str = "git",
        push_branch: bool = True,
        github_app: GitHubAppConfig | None = None,
        token_provider: GitHubAppTokenProvider | None = None,
        runner_fn: SubprocessFn | None = None,
    ) -> None:
        self.repo_root = repo_root
        self.gh_bin = shutil.which(gh_bin) or gh_bin
        self.git_bin = shutil.which(git_bin) or git_bin
        self.push_branch = push_branch
        self._runner_fn: SubprocessFn = runner_fn or subprocess.run
        if token_provider is not None:
            self._token_provider: GitHubAppTokenProvider | None = token_provider
        elif runner_fn is None or github_app is not None:
            self._token_provider = resolve_github_app_provider(
                github_app=github_app,
                repo_root=repo_root,
            )
        else:
            self._token_provider = None

    def _bot_gh_env(self) -> dict[str, str] | None:
        if self._token_provider is None:
            return None
        token = self._token_provider.get_token()
        env = dict(os.environ)
        env["GH_TOKEN"] = token
        env.pop("GITHUB_TOKEN", None)
        return env

    def _bot_git_env(self) -> dict[str, str] | None:
        if self._token_provider is None:
            return None
        token = self._token_provider.get_token()
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GIT_CONFIG_COUNT"] = "3"
        env["GIT_CONFIG_KEY_0"] = "credential.helper"
        env["GIT_CONFIG_VALUE_0"] = ""
        env["GIT_CONFIG_KEY_1"] = "credential.https://github.com.helper"
        env["GIT_CONFIG_VALUE_1"] = ""
        env["GIT_CONFIG_KEY_2"] = "http.https://github.com/.extraheader"
        env["GIT_CONFIG_VALUE_2"] = f"AUTHORIZATION: basic {basic}"
        return env

    def _exec(
        self,
        argv: list[str],
        *,
        check: bool = True,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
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

    def get_pull_request(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> PullRequestInfo | None:
        """Query `gh pr view <selector> --json ...` and parse normalized `PullRequestInfo`."""
        selector = str(pr_number) if pr_number is not None else branch_name
        proc = self._exec(
            [self.gh_bin, "pr", "view", selector, "--json", GH_PR_JSON_FIELDS],
            check=False,
            env=self._bot_gh_env(),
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

    def ensure_pull_request(
        self,
        *,
        spec: SpecContract,
        branch_name: str,
        target_branch: str,
        head_sha: str,
        body: str,
    ) -> PullRequestInfo:
        """Push `branch_name` (as bot when configured) and create or update the GitHub PR."""
        _ = head_sha
        if self.push_branch:
            self._exec(
                [
                    self.git_bin,
                    "-c",
                    "core.hooksPath=/dev/null",
                    "push",
                    "--force-with-lease",
                    "origin",
                    branch_name,
                ],
                env=self._bot_git_env(),
            )

        title = f"{spec.id}: {spec.title}"
        bot_env = self._bot_gh_env()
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
                env=bot_env,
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
            env=bot_env,
        )
        created = self.get_pull_request(branch_name=branch_name)
        if created is None:
            raise GitHostError(f"PR for branch {branch_name!r} not visible after gh pr create")
        return created

    def post_comment(self, *, pr_number: int, body: str) -> None:
        """Post a comment on GitHub PR `pr_number` via `gh pr comment`."""
        self._exec(
            [self.gh_bin, "pr", "comment", str(pr_number), "--body", body],
            env=self._bot_gh_env(),
        )

    def approve_pull_request(
        self, *, pr_number: int, approver: str = "engineer"
    ) -> PullRequestInfo:
        """Submit an approving review via ambient human `gh pr review --approve` identity."""
        _ = approver
        self._exec([self.gh_bin, "pr", "review", str(pr_number), "--approve"])
        refreshed = self.get_pull_request(branch_name="", pr_number=pr_number)
        if refreshed is None:
            raise GitHostError(f"PR #{pr_number} not found after gh pr review --approve")
        return refreshed

    def merge_pull_request(self, *, pr_number: int, target_branch: str, commit_title: str) -> str:
        """Squash-merge `pr_number` via `gh pr merge --squash` and return merge commit OID."""
        _ = target_branch
        bot_env = self._bot_gh_env()
        self._exec(
            [
                self.gh_bin,
                "pr",
                "merge",
                str(pr_number),
                "--squash",
                "--delete-branch",
                "--subject",
                commit_title,
            ],
            env=bot_env,
        )
        view_proc = self._exec(
            [self.gh_bin, "pr", "view", str(pr_number), "--json", "mergeCommit"],
            env=bot_env,
        )
        try:
            payload = json.loads(view_proc.stdout)
        except json.JSONDecodeError as exc:
            raise GitHostError(f"Invalid mergeCommit JSON from gh pr view: {exc}") from exc

        merge_commit = payload.get("mergeCommit") if isinstance(payload, dict) else None
        if isinstance(merge_commit, dict) and merge_commit.get("oid"):
            return str(merge_commit["oid"])
        return "merged"
