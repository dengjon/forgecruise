"""Pure-stdlib `BitbucketAdapter` for Bitbucket Server / Data Center and Bitbucket Cloud."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, Literal

from forgecruise.config import (
    ENV_GITHUB_APP_PRIVATE_KEY,
    ENV_GITHUB_APP_PRIVATE_KEY_B64,
    ENV_GITHUB_APP_PRIVATE_KEY_PATH,
    HostAuthConfig,
    detect_git_origin_url,
)
from forgecruise.hosts.github import GitHostError, _bound_ci_log, _truncate_utf8
from forgecruise.hosts.gitlab import HttpRequestFn, HttpResponse, _default_http_request
from forgecruise.models import (
    CheckStatus,
    MergeStrategy,
    PullRequestInfo,
    PullRequestState,
    SpecContract,
)

SubprocessFn = Callable[..., subprocess.CompletedProcess[str]]
BitbucketFlavor = Literal["server", "cloud"]

_BITBUCKET_SECRET_RE = re.compile(
    r"(?:"
    r"Bearer\s+[A-Za-z0-9._\-+/=]+"
    r"|Basic\s+[A-Za-z0-9._\-+/=]+"
    r"|ATBB[A-Za-z0-9_\-]{6,}"
    r"|ATCTT[A-Za-z0-9_\-=]{6,}"
    r"|BBDC-[A-Za-z0-9_\-]{6,}"
    r"|https?://[^/\s:@]+:[^/\s@]+@"
    r")",
    re.IGNORECASE,
)

_ASKPASS_SCRIPT = (
    "#!/bin/sh\n"
    'case "$1" in\n'
    "  *Username*|*username*) printf '%s\\n' \"${FC_GIT_USERNAME:-}\" ;;\n"
    "  *) printf '%s\\n' \"${FC_GIT_PASSWORD:-}\" ;;\n"
    "esac\n"
)

_BB_FAILED_STATES = frozenset({"FAILED", "STOPPED"})
_BB_PENDING_STATES = frozenset({"INPROGRESS"})


def _scrub_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    cleaned = text
    for secret in secrets:
        if not secret:
            continue
        cleaned = cleaned.replace(secret, "[REDACTED]")
        quoted = urllib.parse.quote(secret, safe="")
        if quoted and quoted != secret:
            cleaned = cleaned.replace(quoted, "[REDACTED]")
    cleaned = _BITBUCKET_SECRET_RE.sub(
        lambda m: (
            "https://[REDACTED]@"
            if m.group(0).lower().startswith(("http://", "https://"))
            else "[REDACTED]"
        ),
        cleaned,
    )
    return cleaned


def _format_auth_header(token: str) -> str:
    if ":" in token:
        encoded = base64.b64encode(token.encode("utf-8")).decode("ascii")
        return f"Basic {encoded}"
    return f"Bearer {token}"


def _git_credentials_from_token(token: str) -> tuple[str, str]:
    if ":" in token:
        user, password = token.split(":", 1)
        return user or "x-token-auth", password
    return "x-token-auth", token


def _is_http_remote(remote_url: str | None) -> bool:
    if not remote_url:
        return False
    lowered = remote_url.strip().lower()
    return lowered.startswith("https://") or lowered.startswith("http://")


def _is_non_http_remote(remote_url: str | None) -> bool:
    if not remote_url:
        return False
    return not _is_http_remote(remote_url)


def _parse_bitbucket_remote(remote_url: str) -> tuple[str | None, str | None, str | None]:
    """Extract `(base_url, project_or_workspace, repo_slug)` from a Bitbucket Git remote URL."""
    cleaned = remote_url.strip()
    if not cleaned:
        return None, None, None

    base_url: str | None = None
    path_part = ""

    scp_match = re.match(r"^(?:[^@/\s]+@)?([^:/\s]+):(.+)$", cleaned)
    if scp_match and "://" not in cleaned:
        host = scp_match.group(1)
        base_url = f"https://{host}"
        path_part = scp_match.group(2)
    else:
        parsed = urllib.parse.urlparse(cleaned)
        if parsed.scheme in {"http", "https", "ssh"} and parsed.hostname:
            scheme = parsed.scheme if parsed.scheme in {"http", "https"} else "https"
            netloc = parsed.hostname
            if parsed.scheme in {"http", "https"} and parsed.port:
                netloc = f"{parsed.hostname}:{parsed.port}"
            base_url = f"{scheme}://{netloc}"
            path_part = parsed.path

    norm_path = path_part.strip("/").removesuffix(".git")
    segments = [seg for seg in norm_path.split("/") if seg]
    # Bitbucket Server HTTP clone URLs commonly use `/scm/<PROJECT>/<slug>.git`
    if len(segments) >= 3 and segments[0].lower() == "scm":
        segments = segments[1:]
    # Bitbucket Server web URLs use `/projects/<PROJECT>/repos/<slug>`
    if len(segments) >= 4 and segments[0].lower() == "projects" and segments[2].lower() == "repos":
        return base_url, segments[1], segments[3]
    if len(segments) >= 2:
        return base_url, segments[-2], segments[-1]
    return base_url, None, None


def _normalize_server_base(raw_base: str) -> str:
    stripped = raw_base.strip().rstrip("/")
    for suffix in ("/rest/api/1.0", "/rest/api/latest"):
        if stripped.endswith(suffix):
            stripped = stripped[: -len(suffix)]
    return stripped


def _normalize_cloud_api_base(raw_base: str) -> str:
    stripped = raw_base.strip().rstrip("/")
    if not stripped:
        return "https://api.bitbucket.org/2.0"
    if stripped.endswith("/2.0"):
        return stripped
    return f"{stripped}/2.0"


def _rollup_build_statuses(values: list[dict[str, Any]] | None) -> tuple[CheckStatus, str]:
    if not values:
        return CheckStatus.PASSED, "No status checks configured"

    failed_names: list[str] = []
    pending_names: list[str] = []
    counted = 0

    for item in values:
        if not isinstance(item, dict):
            continue
        state = str(item.get("state") or "").strip().upper()
        if not state:
            continue
        counted += 1
        name = str(item.get("name") or item.get("key") or "build").strip() or "build"
        if state in _BB_FAILED_STATES:
            failed_names.append(name)
        elif state in _BB_PENDING_STATES:
            pending_names.append(name)

    if counted == 0:
        return CheckStatus.PASSED, "No status checks configured"
    if failed_names:
        return CheckStatus.FAILED, f"Failed builds: {', '.join(failed_names)}"
    if pending_names:
        return CheckStatus.PENDING, f"Pending builds: {', '.join(pending_names)}"
    return CheckStatus.PASSED, f"{counted} check(s) green"


def _is_server_pr_approved(pr_data: Mapping[str, Any]) -> bool:
    entries: list[Mapping[str, Any]] = []
    for list_key in ("reviewers", "participants"):
        raw = pr_data.get(list_key)
        if isinstance(raw, list):
            entries.extend(item for item in raw if isinstance(item, Mapping))

    has_approval = False
    for entry in entries:
        status = str(entry.get("status") or "").strip().upper()
        if status == "NEEDS_WORK":
            return False
        if entry.get("approved") is True or status == "APPROVED":
            has_approval = True
    return has_approval


def _is_cloud_pr_approved(pr_data: Mapping[str, Any]) -> bool:
    participants = pr_data.get("participants")
    if not isinstance(participants, list):
        return False

    has_approval = False
    for entry in participants:
        if not isinstance(entry, Mapping):
            continue
        state = str(entry.get("state") or "").strip().lower()
        if state == "changes_requested":
            return False
        if entry.get("approved") is True or state == "approved":
            has_approval = True
    return has_approval


def _map_bb_state(raw_state: Any) -> PullRequestState:
    upper = str(raw_state or "OPEN").strip().upper()
    if upper == "MERGED":
        return PullRequestState.MERGED
    if upper in {"DECLINED", "SUPERSEDED", "CLOSED"}:
        return PullRequestState.CLOSED
    return PullRequestState.OPEN


def _map_bb_build_state(state: str) -> str:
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


class BitbucketAdapter:
    """Pure-stdlib `GitHostAdapter` for Bitbucket Server / Data Center and Bitbucket Cloud."""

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
        timeout_sec: int = 30,
    ) -> None:
        self.repo_root = repo_root
        self.host_auth = host_auth
        self.repo_url = repo_url
        self.git_bin = shutil.which(git_bin) or git_bin
        self.push_branch = push_branch
        self._http_fn: HttpRequestFn = http_fn or _default_http_request
        self._runner_fn: SubprocessFn = runner_fn or subprocess.run
        self._env_override = env
        self.timeout_sec = timeout_sec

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
        return _scrub_secrets(text, self._known_secrets())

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

    @property
    def flavor(self) -> BitbucketFlavor:
        """Return resolved Bitbucket deployment flavor (`server` or `cloud`)."""
        if self.host_auth and self.host_auth.flavor in {"server", "cloud"}:
            return self.host_auth.flavor
        api_raw = (self.host_auth.api_base_url or "").strip() if self.host_auth else ""
        if api_raw:
            api_host = (urllib.parse.urlparse(api_raw).hostname or "").lower()
            if (
                api_host == "bitbucket.org"
                or api_host.endswith(".bitbucket.org")
                or (not api_host and "bitbucket.org" in api_raw.lower())
            ):
                return "cloud"
            return "server"
        remote = self._effective_remote_url()
        if remote:
            parsed_base, _proj, _slug = _parse_bitbucket_remote(remote)
            if parsed_base:
                remote_host = (urllib.parse.urlparse(parsed_base).hostname or "").lower()
                if remote_host == "bitbucket.org" or remote_host.endswith(".bitbucket.org"):
                    return "cloud"
                if remote_host:
                    return "server"
        if self.host_auth and self.host_auth.project_key:
            return "server"
        return "cloud"

    def _resolve_server_target(self) -> tuple[str, str, str]:
        remote = self._effective_remote_url()
        parsed_base, parsed_proj, parsed_slug = (
            _parse_bitbucket_remote(remote) if remote else (None, None, None)
        )
        raw_base = (
            self.host_auth.api_base_url
            if self.host_auth and self.host_auth.api_base_url
            else parsed_base
        )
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

    def _resolve_cloud_target(self) -> tuple[str, str, str, str]:
        remote = self._effective_remote_url()
        _parsed_base, parsed_ws, parsed_slug = (
            _parse_bitbucket_remote(remote) if remote else (None, None, None)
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

    def _api_request(
        self,
        method: str,
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        use_human_token: bool = False,
    ) -> HttpResponse:
        token = self._require_human_token() if use_human_token else self._require_bot_token()
        headers: dict[str, str] = {
            "Authorization": _format_auth_header(token),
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
            return self._http_fn(method, url, headers, body, self.timeout_sec)
        except GitHostError as exc:
            raise GitHostError(self._scrub(str(exc))) from exc
        except Exception as exc:
            raise GitHostError(self._scrub(f"Bitbucket API {method} failed: {exc}")) from exc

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
            raise GitHostError(f"Bitbucket API {method} failed (HTTP {resp.status}): {detail}")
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
        env = dict(self._env())
        env.pop(ENV_GITHUB_APP_PRIVATE_KEY, None)
        env.pop(ENV_GITHUB_APP_PRIVATE_KEY_B64, None)
        env.pop(ENV_GITHUB_APP_PRIVATE_KEY_PATH, None)
        if self.host_auth and self.host_auth.human_token_env:
            env.pop(self.host_auth.human_token_env, None)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GCM_INTERACTIVE"] = "never"

        prefix = [self.git_bin, "-c", "core.hooksPath=/dev/null"]
        bot_token = self._resolve_bot_token()
        remote_url = self._effective_remote_url()
        use_askpass = bool(bot_token) and not _is_non_http_remote(remote_url)

        if use_askpass and bot_token is not None:
            username, password = _git_credentials_from_token(bot_token)
            with tempfile.TemporaryDirectory(prefix="fc-bitbucket-askpass-") as tmp_dir:
                askpass_file = Path(tmp_dir) / "askpass.sh"
                fd = os.open(askpass_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(_ASKPASS_SCRIPT)
                env["GIT_ASKPASS"] = str(askpass_file)
                env["FC_GIT_USERNAME"] = username
                env["FC_GIT_PASSWORD"] = password
                cmd = [*prefix, "-c", "credential.helper=", *args]
                proc = self._runner_fn(
                    cmd,
                    cwd=self.repo_root,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
        else:
            cmd = [*prefix, *args]
            proc = self._runner_fn(
                cmd,
                cwd=self.repo_root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

        if check and proc.returncode != 0:
            detail = self._scrub(
                proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            )
            raise GitHostError(f"Git operation failed ({' '.join(args[:2])}): {detail}")
        return proc

    # ------------------------------------------------------------------
    # Git Branch Provisioning (shared across Server and Cloud)
    # ------------------------------------------------------------------

    def ensure_branch(self, *, branch_name: str, base_branch: str) -> str:
        """Atomically ensure remote `branch_name` exists from `base_branch` (race-safe)."""
        existing = self._exec_git(
            ["rev-parse", "--verify", f"refs/remotes/origin/{branch_name}"],
            check=False,
        )
        if existing.returncode == 0 and existing.stdout.strip():
            return existing.stdout.strip()

        base_sha: str | None = None
        for ref in (f"refs/remotes/origin/{base_branch}", f"refs/heads/{base_branch}"):
            proc = self._exec_git(["rev-parse", "--verify", ref], check=False)
            if proc.returncode == 0 and proc.stdout.strip():
                base_sha = proc.stdout.strip()
                break

        if base_sha is None and self.push_branch:
            self._exec_git(["fetch", "origin", base_branch], check=False)
            proc = self._exec_git(
                ["rev-parse", "--verify", f"refs/remotes/origin/{base_branch}"],
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                base_sha = proc.stdout.strip()

        if base_sha is None:
            raise GitHostError(f"Base branch {base_branch!r} not found in {self.repo_root}")

        if not self.push_branch:
            self._exec_git(["branch", branch_name, base_sha], check=False)
            return base_sha

        push_proc = self._exec_git(
            ["push", "origin", f"{base_sha}:refs/heads/{branch_name}"],
            check=False,
        )
        fetch_proc = self._exec_git(["fetch", "origin", branch_name], check=False)
        ref_proc = self._exec_git(
            ["rev-parse", "--verify", f"refs/remotes/origin/{branch_name}"],
            check=False,
        )
        if push_proc.returncode != 0:
            if fetch_proc.returncode == 0 and ref_proc.returncode == 0 and ref_proc.stdout.strip():
                return ref_proc.stdout.strip()
            detail = self._scrub(
                push_proc.stderr.strip()
                or push_proc.stdout.strip()
                or f"exit {push_proc.returncode}"
            )
            raise GitHostError(
                f"Failed to provision remote branch {branch_name!r} from {base_branch!r}: {detail}"
            )

        if ref_proc.returncode == 0 and ref_proc.stdout.strip():
            return ref_proc.stdout.strip()
        return base_sha

    # ------------------------------------------------------------------
    # Bitbucket Server / Data Center Helpers
    # ------------------------------------------------------------------

    def _server_repo_prefix(self) -> tuple[str, str, str, str]:
        base_url, project_key, repo_slug = self._resolve_server_target()
        enc_proj = urllib.parse.quote(project_key, safe="")
        enc_slug = urllib.parse.quote(repo_slug, safe="")
        repo_api = f"{base_url}/rest/api/1.0/projects/{enc_proj}/repos/{enc_slug}"
        return base_url, project_key, repo_slug, repo_api

    def _server_canonical_pr_url(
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

    def _server_fetch_build_statuses(self, base_url: str, sha: str) -> list[dict[str, Any]]:
        if not sha:
            return []
        url = f"{base_url}/rest/build-status/1.0/commits/{urllib.parse.quote(sha, safe='')}"
        resp = self._api_request("GET", url)
        if not (200 <= resp.status < 300) or not resp.body:
            return []
        try:
            payload = resp.json()
        except json.JSONDecodeError:
            return []
        values = payload.get("values") if isinstance(payload, Mapping) else None
        if not isinstance(values, list):
            return []
        return [item for item in values if isinstance(item, dict)]

    def _server_is_mergeable(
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
                pass
        props = pr_data.get("properties")
        if isinstance(props, Mapping):
            merge_res = props.get("mergeResult")
            if isinstance(merge_res, Mapping):
                outcome = str(merge_res.get("outcome") or "").strip().upper()
                if outcome == "CONFLICTED":
                    return False
        return True

    def _server_hydrate_pr(self, pr_data: Mapping[str, Any]) -> PullRequestInfo:
        base_url, project_key, repo_slug, repo_api = self._server_repo_prefix()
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

        state = _map_bb_state(pr_data.get("state"))
        approved = _is_server_pr_approved(pr_data)
        statuses = self._server_fetch_build_statuses(base_url, head_sha)
        checks_status, checks_summary = _rollup_build_statuses(statuses)
        mergeable = self._server_is_mergeable(repo_api, pr_data, pr_id, state)
        web_url = self._server_canonical_pr_url(pr_data, pr_id, base_url, project_key, repo_slug)
        return PullRequestInfo(
            number=pr_id,
            url=web_url,
            branch_name=branch_name,
            target_branch=target_branch,
            head_sha=head_sha,
            state=state,
            approved=approved,
            checks_status=checks_status,
            checks_summary=checks_summary,
            mergeable=mergeable,
        )

    def _server_list_prs(
        self, query: str, *, strict: bool = False, max_pages: int = 50
    ) -> list[dict[str, Any]]:
        _base, _proj, _slug, repo_api = self._server_repo_prefix()
        collected: list[dict[str, Any]] = []
        start: int | None = None
        seen_starts: set[int] = set()
        for _ in range(max_pages):
            url = f"{repo_api}/pull-requests?{query}"
            if start is not None:
                url = f"{url}&start={start}"
            data = self._api_json("GET", url)
            values = data.get("values") if isinstance(data, Mapping) else None
            if not isinstance(values, list):
                if strict and start is None:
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
                break
            seen_starts.add(next_start)
            start = next_start
        return collected

    def _server_find_raw_pr(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> dict[str, Any] | None:
        _base, _proj, _slug, repo_api = self._server_repo_prefix()
        if pr_number is not None:
            data = self._api_json("GET", f"{repo_api}/pull-requests/{pr_number}", allow_404=True)
            return dict(data) if isinstance(data, Mapping) else None

        encoded_ref = urllib.parse.quote(f"refs/heads/{branch_name}", safe="")
        for state_param in ("OPEN", "ALL"):
            query = f"state={state_param}&direction=OUTGOING&at={encoded_ref}&limit=100"
            items = self._server_list_prs(query)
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

    # ------------------------------------------------------------------
    # Bitbucket Cloud Helpers
    # ------------------------------------------------------------------

    def _cloud_repo_prefix(self) -> tuple[str, str, str, str, str]:
        api_base, web_base, workspace, repo_slug = self._resolve_cloud_target()
        enc_ws = urllib.parse.quote(workspace, safe="")
        enc_slug = urllib.parse.quote(repo_slug, safe="")
        repo_api = f"{api_base}/repositories/{enc_ws}/{enc_slug}"
        return api_base, web_base, workspace, repo_slug, repo_api

    def _cloud_canonical_pr_url(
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

    def _cloud_fetch_build_statuses(self, repo_api: str, sha: str) -> list[dict[str, Any]]:
        if not sha:
            return []
        url = f"{repo_api}/commit/{urllib.parse.quote(sha, safe='')}/statuses"
        resp = self._api_request("GET", url)
        if not (200 <= resp.status < 300) or not resp.body:
            return []
        try:
            payload = resp.json()
        except json.JSONDecodeError:
            return []
        values = payload.get("values") if isinstance(payload, Mapping) else None
        if not isinstance(values, list):
            return []
        return [item for item in values if isinstance(item, dict)]

    def _cloud_is_mergeable(self, pr_data: Mapping[str, Any]) -> bool:
        if pr_data.get("mergeable") is False or pr_data.get("has_conflicts") is True:
            return False
        conflicts = pr_data.get("conflicts")
        return not (isinstance(conflicts, list) and len(conflicts) > 0)

    def _cloud_hydrate_pr(self, pr_data: Mapping[str, Any]) -> PullRequestInfo:
        _api, web_base, workspace, repo_slug, repo_api = self._cloud_repo_prefix()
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
                head_sha = str(commit.get("hash") or "")
        target_branch = ""
        if isinstance(dest, Mapping):
            br = dest.get("branch")
            if isinstance(br, Mapping):
                target_branch = str(br.get("name") or "")

        state = _map_bb_state(pr_data.get("state"))
        approved = _is_cloud_pr_approved(pr_data)
        statuses = self._cloud_fetch_build_statuses(repo_api, head_sha)
        checks_status, checks_summary = _rollup_build_statuses(statuses)
        mergeable = self._cloud_is_mergeable(pr_data)
        web_url = self._cloud_canonical_pr_url(pr_data, pr_id, web_base, workspace, repo_slug)
        return PullRequestInfo(
            number=pr_id,
            url=web_url,
            branch_name=branch_name,
            target_branch=target_branch,
            head_sha=head_sha,
            state=state,
            approved=approved,
            checks_status=checks_status,
            checks_summary=checks_summary,
            mergeable=mergeable,
        )

    def _cloud_find_raw_pr(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> dict[str, Any] | None:
        _api, _web, _ws, _slug, repo_api = self._cloud_repo_prefix()
        if pr_number is not None:
            data = self._api_json("GET", f"{repo_api}/pullrequests/{pr_number}", allow_404=True)
            return dict(data) if isinstance(data, Mapping) else None

        escaped = branch_name.replace('"', '\\"')
        query = urllib.parse.quote(f'source.branch.name="{escaped}"', safe="")

        for state_params in ("state=OPEN", "state=MERGED&state=DECLINED"):
            data = self._api_json(
                "GET", f"{repo_api}/pullrequests?{state_params}&q={query}&pagelen=20"
            )
            values = data.get("values") if isinstance(data, Mapping) else None
            if not isinstance(values, list):
                continue
            for item in values:
                if not isinstance(item, Mapping):
                    continue
                src = item.get("source")
                br = src.get("branch") if isinstance(src, Mapping) else None
                if isinstance(br, Mapping) and str(br.get("name") or "") == branch_name:
                    # Fetch full detail when list item omits participants
                    if "participants" not in item and item.get("id") is not None:
                        full = self._api_json(
                            "GET", f"{repo_api}/pullrequests/{int(item['id'])}", allow_404=True
                        )
                        if isinstance(full, Mapping):
                            return dict(full)
                    return dict(item)
        return None

    # ------------------------------------------------------------------
    # Public `GitHostAdapter` Interface
    # ------------------------------------------------------------------

    def get_pull_request(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> PullRequestInfo | None:
        """Fetch PR state, approvals, build status rollup, and mergeability."""
        if self.flavor == "server":
            raw = self._server_find_raw_pr(branch_name=branch_name, pr_number=pr_number)
            return self._server_hydrate_pr(raw) if raw is not None else None
        raw = self._cloud_find_raw_pr(branch_name=branch_name, pr_number=pr_number)
        return self._cloud_hydrate_pr(raw) if raw is not None else None

    def list_open_pull_requests(self, branch_prefix: str = "fc/") -> list[PullRequestInfo]:
        """List open Bitbucket Pull Requests whose source branch starts with `branch_prefix`."""
        results: list[PullRequestInfo] = []
        if self.flavor == "server":
            server_items = self._server_list_prs("state=OPEN&limit=100", strict=True)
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
                pr = self._server_hydrate_pr(item)
                if pr.state == PullRequestState.OPEN:
                    results.append(pr)
        else:
            _api, _web, _ws, _slug, repo_api = self._cloud_repo_prefix()
            data = self._api_json("GET", f"{repo_api}/pullrequests?state=OPEN&pagelen=50")
            values = data.get("values") if isinstance(data, Mapping) else None
            if not isinstance(values, list):
                raise GitHostError("Expected 'values' array from Bitbucket Cloud pullrequests")
            for item in values:
                if not isinstance(item, Mapping):
                    continue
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
                pr = self._cloud_hydrate_pr(hydrated_src)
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
    ) -> PullRequestInfo:
        """Push `branch_name` (honoring `force_push`) and create or update the Bitbucket PR."""
        if self.push_branch:
            if force_push:
                self._exec_git(["push", "--force-with-lease", "origin", branch_name])
            else:
                remote_proc = self._exec_git(
                    ["rev-parse", "--verify", f"refs/remotes/origin/{branch_name}"],
                    check=False,
                )
                remote_sha = remote_proc.stdout.strip() if remote_proc.returncode == 0 else ""
                if not head_sha or remote_sha != head_sha:
                    self._exec_git(["push", "origin", branch_name])

        title = f"{spec.id}: {spec.title}"
        if self.flavor == "server":
            return self._server_ensure_pull_request(
                branch_name=branch_name,
                target_branch=target_branch,
                title=title,
                body=body,
            )
        return self._cloud_ensure_pull_request(
            branch_name=branch_name,
            target_branch=target_branch,
            title=title,
            body=body,
        )

    def _server_build_update_payload(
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
        reviewers = existing_raw.get("reviewers")
        if isinstance(reviewers, list):
            payload["reviewers"] = reviewers
        return payload

    def _server_ensure_pull_request(
        self,
        *,
        branch_name: str,
        target_branch: str,
        title: str,
        body: str,
    ) -> PullRequestInfo:
        _base, project_key, repo_slug, repo_api = self._server_repo_prefix()
        existing = self._server_find_raw_pr(branch_name=branch_name)
        if existing is not None and _map_bb_state(existing.get("state")) == PullRequestState.OPEN:
            pr_id = int(existing["id"])
            update_payload = self._server_build_update_payload(
                existing,
                pr_id=pr_id,
                project_key=project_key,
                repo_slug=repo_slug,
                branch_name=branch_name,
                target_branch=target_branch,
                title=title,
                body=body,
            )
            resp = self._api_request(
                "PUT", f"{repo_api}/pull-requests/{pr_id}", payload=update_payload
            )
            if resp.status == 409:
                # Optimistic concurrency retry with freshly fetched PR version
                latest = self._server_find_raw_pr(branch_name=branch_name, pr_number=pr_id)
                if latest is not None:
                    retry_payload = self._server_build_update_payload(
                        latest,
                        pr_id=pr_id,
                        project_key=project_key,
                        repo_slug=repo_slug,
                        branch_name=branch_name,
                        target_branch=target_branch,
                        title=title,
                        body=body,
                    )
                    resp = self._api_request(
                        "PUT", f"{repo_api}/pull-requests/{pr_id}", payload=retry_payload
                    )
            if not (200 <= resp.status < 300):
                detail = self._scrub(resp.text.strip() or f"HTTP {resp.status}")
                raise GitHostError(
                    f"Bitbucket Server PR #{pr_id} update failed (HTTP {resp.status}): {detail}"
                )
            try:
                updated_raw = resp.json() if resp.body else {}
            except json.JSONDecodeError as exc:
                raise GitHostError(
                    self._scrub(f"Invalid JSON from Bitbucket Server PR update: {exc}")
                ) from exc
            if isinstance(updated_raw, Mapping) and "id" in updated_raw:
                return self._server_hydrate_pr(updated_raw)
            refreshed = self.get_pull_request(branch_name=branch_name, pr_number=pr_id)
            if refreshed is None:
                raise GitHostError(f"Bitbucket Server PR #{pr_id} disappeared after update")
            return refreshed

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
        created = self._api_json("POST", f"{repo_api}/pull-requests", payload=create_payload)
        if isinstance(created, Mapping) and "id" in created:
            return self._server_hydrate_pr(created)
        fetched = self.get_pull_request(branch_name=branch_name)
        if fetched is None:
            raise GitHostError(
                f"Bitbucket Server PR for branch {branch_name!r} not visible after creation"
            )
        return fetched

    def _cloud_ensure_pull_request(
        self,
        *,
        branch_name: str,
        target_branch: str,
        title: str,
        body: str,
    ) -> PullRequestInfo:
        _api, _web, _ws, _slug, repo_api = self._cloud_repo_prefix()
        existing = self._cloud_find_raw_pr(branch_name=branch_name)
        if existing is not None and _map_bb_state(existing.get("state")) == PullRequestState.OPEN:
            pr_id = int(existing["id"])
            updated = self._api_json(
                "PUT",
                f"{repo_api}/pullrequests/{pr_id}",
                payload={
                    "title": title,
                    "description": body,
                    "destination": {"branch": {"name": target_branch}},
                },
            )
            if isinstance(updated, Mapping) and "id" in updated:
                return self._cloud_hydrate_pr(updated)
            refreshed = self.get_pull_request(branch_name=branch_name, pr_number=pr_id)
            if refreshed is None:
                raise GitHostError(f"Bitbucket Cloud PR #{pr_id} disappeared after update")
            return refreshed

        created = self._api_json(
            "POST",
            f"{repo_api}/pullrequests",
            payload={
                "title": title,
                "description": body,
                "source": {"branch": {"name": branch_name}},
                "destination": {"branch": {"name": target_branch}},
                "close_source_branch": True,
            },
        )
        if isinstance(created, Mapping) and "id" in created:
            return self._cloud_hydrate_pr(created)
        fetched = self.get_pull_request(branch_name=branch_name)
        if fetched is None:
            raise GitHostError(
                f"Bitbucket Cloud PR for branch {branch_name!r} not visible after creation"
            )
        return fetched

    def get_failed_checks_log(
        self, *, pr_number: int, head_sha: str, max_bytes: int = 12288
    ) -> str:
        """Fetch bounded UTF-8 failed Bitbucket build-status diagnostics (fail-safe `""`)."""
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

            if self.flavor == "server":
                base_url, _proj, _slug, _repo_api = self._server_repo_prefix()
                statuses = self._server_fetch_build_statuses(base_url, effective_sha)
            else:
                _api, _web, _ws, _slug, repo_api = self._cloud_repo_prefix()
                statuses = self._cloud_fetch_build_statuses(repo_api, effective_sha)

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
            bounded = _bound_ci_log(
                raw_text, max_bytes=max_bytes, extra_secrets=self._known_secrets()
            )
            return _truncate_utf8(self._scrub(bounded), max_bytes)
        except Exception:
            return ""

    def post_comment(self, *, pr_number: int, body: str) -> None:
        """Publish a review or verification comment on Bitbucket PR `#pr_number` as Bot."""
        if self.flavor == "server":
            _base, _proj, _slug, repo_api = self._server_repo_prefix()
            self._api_json(
                "POST",
                f"{repo_api}/pull-requests/{pr_number}/comments",
                payload={"text": body},
            )
            return
        _api, _web, _ws, _slug, repo_api = self._cloud_repo_prefix()
        self._api_json(
            "POST",
            f"{repo_api}/pullrequests/{pr_number}/comments",
            payload={"content": {"raw": body}},
        )

    def approve_pull_request(
        self, *, pr_number: int, approver: str = "engineer"
    ) -> PullRequestInfo:
        """Approve Bitbucket PR `#pr_number` strictly using the separate `human_token_env`."""
        _ = approver
        if self.flavor == "server":
            _base, _proj, _slug, repo_api = self._server_repo_prefix()
            self._api_json(
                "POST",
                f"{repo_api}/pull-requests/{pr_number}/approve",
                payload={},
                use_human_token=True,
            )
        else:
            _api, _web, _ws, _slug, repo_api = self._cloud_repo_prefix()
            self._api_json(
                "POST",
                f"{repo_api}/pullrequests/{pr_number}/approve",
                payload={},
                use_human_token=True,
            )

        refreshed = self.get_pull_request(branch_name="", pr_number=pr_number)
        if refreshed is None:
            raise GitHostError(f"Bitbucket PR #{pr_number} not found after human approval")
        return refreshed

    def merge_pull_request(
        self,
        *,
        pr_number: int,
        target_branch: str,
        commit_title: str,
        merge_strategy: MergeStrategy = MergeStrategy.SQUASH,
    ) -> str:
        """Merge Bitbucket PR `#pr_number` (`squash`/`merge`/`rebase`) and refresh target ref."""
        if self.flavor == "server":
            merge_sha = self._server_merge_pr(
                pr_number=pr_number,
                commit_title=commit_title,
                merge_strategy=merge_strategy,
            )
        else:
            merge_sha = self._cloud_merge_pr(
                pr_number=pr_number,
                commit_title=commit_title,
                merge_strategy=merge_strategy,
            )

        if self.push_branch and target_branch:
            self._exec_git(["fetch", "origin", target_branch], check=False)
        return merge_sha

    def _server_merge_pr(
        self,
        *,
        pr_number: int,
        commit_title: str,
        merge_strategy: MergeStrategy,
    ) -> str:
        _base, _proj, _slug, repo_api = self._server_repo_prefix()
        raw_pr = self._server_find_raw_pr(branch_name="", pr_number=pr_number)
        if raw_pr is None:
            raise GitHostError(f"Bitbucket Server PR #{pr_number} not found")

        strategy_map = {
            MergeStrategy.SQUASH: "squash",
            MergeStrategy.MERGE: "merge-commit",
            MergeStrategy.REBASE: "rebase-ff-only",
        }
        strategy_id = strategy_map[merge_strategy]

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
            latest = self._server_find_raw_pr(branch_name="", pr_number=pr_number)
            if latest is not None:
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
                f"Bitbucket Server PR #{pr_number} merge failed (HTTP {resp.status}): {detail}"
            )
        try:
            merged = resp.json() if resp.body else {}
        except json.JSONDecodeError as exc:
            raise GitHostError(
                self._scrub(f"Invalid JSON from Bitbucket Server merge: {exc}")
            ) from exc

        if isinstance(merged, Mapping):
            props = merged.get("properties")
            if isinstance(props, Mapping):
                mc = props.get("mergeCommit")
                if isinstance(mc, Mapping):
                    mc_id = mc.get("id")
                    if isinstance(mc_id, str) and mc_id.strip():
                        return mc_id.strip()
            mc = merged.get("mergeCommit")
            if isinstance(mc, Mapping):
                mc_id = mc.get("id")
                if isinstance(mc_id, str) and mc_id.strip():
                    return mc_id.strip()
        return "merged"

    def _cloud_merge_pr(
        self,
        *,
        pr_number: int,
        commit_title: str,
        merge_strategy: MergeStrategy,
    ) -> str:
        _api, _web, _ws, _slug, repo_api = self._cloud_repo_prefix()
        strategy_map = {
            MergeStrategy.SQUASH: "squash",
            MergeStrategy.MERGE: "merge_commit",
            MergeStrategy.REBASE: "fast_forward",
        }
        merged = self._api_json(
            "POST",
            f"{repo_api}/pullrequests/{pr_number}/merge",
            payload={
                "type": "pullrequest",
                "message": commit_title,
                "close_source_branch": True,
                "merge_strategy": strategy_map[merge_strategy],
            },
        )
        if isinstance(merged, Mapping):
            mc = merged.get("merge_commit")
            if isinstance(mc, Mapping):
                commit_hash = mc.get("hash")
                if isinstance(commit_hash, str) and commit_hash.strip():
                    return commit_hash.strip()
        return "merged"

    def set_commit_status(
        self,
        sha: str,
        state: str,
        context: str,
        description: str = "",
        target_url: str | None = None,
    ) -> None:
        """Publish a Bitbucket Server or Cloud build status for `sha`."""
        clean_sha = sha.strip()
        clean_context = context.strip()
        if not clean_sha:
            raise GitHostError("Commit SHA cannot be empty when setting commit status")
        if not clean_context:
            raise GitHostError("Commit status context cannot be empty")

        bb_state = _map_bb_build_state(state)
        if self.flavor == "server":
            base_url, project_key, repo_slug, _repo_api = self._server_repo_prefix()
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
            return

        _api, web_base, workspace, repo_slug, repo_api = self._cloud_repo_prefix()
        enc_ws = urllib.parse.quote(workspace, safe="")
        enc_slug = urllib.parse.quote(repo_slug, safe="")
        fallback_url = f"{web_base}/{enc_ws}/{enc_slug}/commits/{clean_sha}"
        payload = {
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
