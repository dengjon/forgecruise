"""Pure-stdlib `GitLabAdapter` for GitLab SaaS and Self-Managed REST API v4."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from forgecruise.config import (
    ENV_GITHUB_APP_PRIVATE_KEY,
    ENV_GITHUB_APP_PRIVATE_KEY_B64,
    ENV_GITHUB_APP_PRIVATE_KEY_PATH,
    HostAuthConfig,
    detect_git_origin_url,
)
from forgecruise.hosts.github import GitHostError, _bound_ci_log, _truncate_utf8
from forgecruise.models import (
    CheckStatus,
    MergeStrategy,
    PullRequestInfo,
    PullRequestState,
    SpecContract,
)

SubprocessFn = Callable[..., subprocess.CompletedProcess[str]]

_GITLAB_SECRET_RE = re.compile(
    r"(?:"
    r"PRIVATE-TOKEN:\s*\S+"
    r"|Bearer\s+[A-Za-z0-9._\-+/=]+"
    r"|Basic\s+[A-Za-z0-9._\-+/=]+"
    r"|gl(?:pat|rt|dt|cbt|oas|ft)-[A-Za-z0-9_\-]{6,}"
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

_GITLAB_FAILED_STATUSES = frozenset({"failed", "canceled", "cancelled"})
_GITLAB_PENDING_STATUSES = frozenset(
    {"pending", "running", "created", "waiting_for_resource", "preparing", "scheduled"}
)
_GITLAB_PASSED_STATUSES = frozenset({"success", "manual", "skipped"})
_GITLAB_CONFLICT_MERGE_STATUSES = frozenset(
    {"cannot_be_merged", "cannot_be_merged_recheck", "conflict"}
)


@dataclass(frozen=True)
class HttpResponse:
    """Minimal HTTP response envelope used by pure-stdlib host adapters."""

    status: int
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        """Decode response body as UTF-8 with replacement."""
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        """Parse response body as JSON."""
        return json.loads(self.text)


HttpRequestFn = Callable[[str, str, dict[str, str], bytes | None, int], HttpResponse]


def _default_http_request(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: int,
) -> HttpResponse:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return HttpResponse(status=int(resp.status), body=resp.read(), headers=resp_headers)
    except urllib.error.HTTPError as exc:
        err_body = exc.read() if exc.fp is not None else b""
        err_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        return HttpResponse(status=int(exc.code), body=err_body, headers=err_headers)
    except OSError as exc:
        raise GitHostError(f"GitLab HTTP request failed ({method}): {exc}") from exc


def _scrub_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    cleaned = text
    for secret in secrets:
        if not secret:
            continue
        cleaned = cleaned.replace(secret, "[REDACTED]")
        quoted = urllib.parse.quote(secret, safe="")
        if quoted and quoted != secret:
            cleaned = cleaned.replace(quoted, "[REDACTED]")
    cleaned = _GITLAB_SECRET_RE.sub(
        lambda m: (
            "https://[REDACTED]@"
            if m.group(0).lower().startswith(("http://", "https://"))
            else "[REDACTED]"
        ),
        cleaned,
    )
    return cleaned


def _parse_gitlab_remote(remote_url: str) -> tuple[str | None, str | None]:
    """Extract `(web_base_url, project_path)` from an HTTPS or SSH GitLab remote URL."""
    cleaned = remote_url.strip()
    if not cleaned:
        return None, None

    # SCP-like syntax: git@gitlab.example.com:group/sub/repo.git
    scp_match = re.match(r"^(?:[^@/\s]+@)?([^:/\s]+):(.+)$", cleaned)
    if scp_match and "://" not in cleaned:
        host = scp_match.group(1)
        path_part = scp_match.group(2).strip("/").removesuffix(".git")
        if path_part:
            return f"https://{host}", path_part
        return f"https://{host}", None

    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme in {"http", "https", "ssh"} and parsed.hostname:
        scheme = parsed.scheme if parsed.scheme in {"http", "https"} else "https"
        netloc = parsed.hostname
        if parsed.scheme in {"http", "https"} and parsed.port:
            netloc = f"{parsed.hostname}:{parsed.port}"
        path_part = parsed.path.strip("/").removesuffix(".git")
        return f"{scheme}://{netloc}", (path_part or None)

    return None, None


def _is_http_remote(remote_url: str | None) -> bool:
    if not remote_url:
        return False
    lowered = remote_url.strip().lower()
    return lowered.startswith("https://") or lowered.startswith("http://")


def _is_non_http_remote(remote_url: str | None) -> bool:
    if not remote_url:
        return False
    return not _is_http_remote(remote_url)


def _normalize_gitlab_api_base(raw_base: str) -> str:
    stripped = raw_base.strip().rstrip("/")
    if not stripped:
        return "https://gitlab.com/api/v4"
    if stripped.endswith("/api/v4"):
        return stripped
    return f"{stripped}/api/v4"


def _is_gitlab_mr_approved(approvals_data: Mapping[str, Any] | None) -> bool:
    if not isinstance(approvals_data, Mapping):
        return False
    approved_by = approvals_data.get("approved_by")
    has_approver = isinstance(approved_by, list) and len(approved_by) > 0
    if not has_approver:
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
    return True


def _rollup_gitlab_checks(
    head_pipeline: Mapping[str, Any] | None,
    commit_statuses: list[dict[str, Any]] | None,
) -> tuple[CheckStatus, str]:
    failed_names: list[str] = []
    pending_names: list[str] = []
    total_checks = 0

    if isinstance(head_pipeline, Mapping):
        pipe_status = str(head_pipeline.get("status") or "").strip().lower()
        if pipe_status:
            total_checks += 1
            pipe_id = head_pipeline.get("id")
            pipe_label = f"pipeline #{pipe_id}" if pipe_id is not None else "pipeline"
            if pipe_status in _GITLAB_FAILED_STATUSES:
                failed_names.append(f"{pipe_label} ({pipe_status})")
            elif pipe_status in _GITLAB_PENDING_STATUSES:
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
        total_checks += 1
        if status in _GITLAB_FAILED_STATUSES:
            failed_names.append(name)
        elif status in _GITLAB_PENDING_STATUSES:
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
        timeout_sec: int = 30,
        rebase_poll_interval_sec: float = 1.0,
        rebase_timeout_sec: float = 60.0,
        sleep_fn: Callable[[float], None] | None = None,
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
        self.rebase_poll_interval_sec = rebase_poll_interval_sec
        self.rebase_timeout_sec = rebase_timeout_sec
        self._sleep_fn: Callable[[float], None] = sleep_fn or time.sleep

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
        parsed_web_base, parsed_path = _parse_gitlab_remote(remote) if remote else (None, None)

        if self.host_auth and self.host_auth.api_base_url:
            api_base = _normalize_gitlab_api_base(self.host_auth.api_base_url)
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
            return self._http_fn(method, url, headers, body, self.timeout_sec)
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
            with tempfile.TemporaryDirectory(prefix="fc-gitlab-askpass-") as tmp_dir:
                askpass_file = Path(tmp_dir) / "askpass.sh"
                fd = os.open(askpass_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(_ASKPASS_SCRIPT)
                env["GIT_ASKPASS"] = str(askpass_file)
                env["FC_GIT_USERNAME"] = "oauth2"
                env["FC_GIT_PASSWORD"] = bot_token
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
        approved = _is_gitlab_mr_approved(approvals_data)

        head_pipeline = mr_data.get("head_pipeline")
        pipeline_map = head_pipeline if isinstance(head_pipeline, Mapping) else None

        commit_statuses: list[dict[str, Any]] | None = None
        if head_sha:
            st_resp = self._api_request(
                "GET",
                f"repository/commits/{urllib.parse.quote(head_sha, safe='')}/statuses?per_page=100",
            )
            if 200 <= st_resp.status < 300 and st_resp.body:
                try:
                    parsed_st = st_resp.json()
                    if isinstance(parsed_st, list):
                        commit_statuses = [item for item in parsed_st if isinstance(item, dict)]
                except json.JSONDecodeError:
                    commit_statuses = None

        checks_status, checks_summary = _rollup_gitlab_checks(pipeline_map, commit_statuses)
        return PullRequestInfo(
            number=iid,
            url=self._canonical_mr_url(mr_data, iid),
            branch_name=branch_name,
            target_branch=target_branch,
            head_sha=head_sha,
            state=state,
            approved=approved,
            checks_status=checks_status,
            checks_summary=checks_summary,
            mergeable=_is_gitlab_mr_mergeable(mr_data),
        )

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
        """List open GitLab Merge Requests whose source branch starts with `branch_prefix`."""
        listing = self._api_json("GET", "merge_requests?state=opened&per_page=100")
        if not isinstance(listing, list):
            raise GitHostError("Expected JSON array from GitLab merge_requests endpoint")

        results: list[PullRequestInfo] = []
        for item in listing:
            if not isinstance(item, Mapping):
                continue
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
    ) -> PullRequestInfo:
        """Push `branch_name` (honoring `force_push`) and create or update the GitLab MR."""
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
        existing = self.get_pull_request(branch_name=branch_name)
        if existing is not None and existing.state == PullRequestState.OPEN:
            updated = self._api_json(
                "PUT",
                f"merge_requests/{existing.number}",
                payload={
                    "title": title,
                    "description": body,
                    "target_branch": target_branch,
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
                "remove_source_branch": True,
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
            if (
                wanted_sha
                and mr_sha
                and not (mr_sha.startswith(wanted_sha) or wanted_sha.startswith(mr_sha))
            ):
                return ""

            secrets = self._known_secrets()
            sections: list[str] = []

            pipeline_id: int | None = None
            head_pipeline = mr_data.get("head_pipeline")
            if isinstance(head_pipeline, Mapping):
                p_status = str(head_pipeline.get("status") or "").strip().lower()
                if p_status in _GITLAB_FAILED_STATUSES and head_pipeline.get("id") is not None:
                    pipeline_id = int(head_pipeline["id"])

            if pipeline_id is None:
                pipes_resp = self._api_request(
                    "GET", f"merge_requests/{pr_number}/pipelines?per_page=5"
                )
                if 200 <= pipes_resp.status < 300 and pipes_resp.body:
                    pipes = pipes_resp.json()
                    if isinstance(pipes, list):
                        for pipe in pipes:
                            if not isinstance(pipe, Mapping):
                                continue
                            p_status = str(pipe.get("status") or "").strip().lower()
                            if p_status in _GITLAB_FAILED_STATUSES and pipe.get("id") is not None:
                                pipeline_id = int(pipe["id"])
                                break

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
                        "GET", f"jobs/{job_id}/trace", accept="text/plain"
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
                        excerpt = _bound_ci_log(
                            scrubbed_raw, max_bytes=per_job_budget, extra_secrets=secrets
                        )
                        if excerpt:
                            sections.append(excerpt)
                    else:
                        excerpt = _bound_ci_log(
                            scrubbed_raw, max_bytes=body_budget, extra_secrets=secrets
                        )
                        if excerpt:
                            sections.append(f"{header}{excerpt}")

            if not sections and (wanted_sha or mr_sha):
                effective_sha = wanted_sha or mr_sha
                enc_sha = urllib.parse.quote(effective_sha, safe="")
                st_resp = self._api_request(
                    "GET",
                    f"repository/commits/{enc_sha}/statuses?per_page=100",
                )
                if 200 <= st_resp.status < 300 and st_resp.body:
                    parsed_st = st_resp.json()
                    if isinstance(parsed_st, list):
                        lines: list[str] = []
                        for entry in parsed_st:
                            if not isinstance(entry, Mapping):
                                continue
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
                                _bound_ci_log(
                                    "\n".join(lines), max_bytes=max_bytes, extra_secrets=secrets
                                )
                            )

            if not sections:
                return ""
            return _truncate_utf8(self._scrub("\n\n".join(sections)), max_bytes)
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
    ) -> str:
        """Merge GitLab MR `!pr_number` (`squash`/`merge`/`rebase`) and refresh target ref."""
        if merge_strategy == MergeStrategy.REBASE:
            rebase_resp = self._api_json("PUT", f"merge_requests/{pr_number}/rebase", payload={})
            self._wait_for_rebase(pr_number, rebase_resp)
            merge_payload: dict[str, Any] = {
                "squash": False,
                "should_remove_source_branch": True,
            }
        elif merge_strategy == MergeStrategy.MERGE:
            merge_payload = {
                "squash": False,
                "should_remove_source_branch": True,
                "merge_commit_message": commit_title,
            }
        else:
            merge_payload = {
                "squash": True,
                "should_remove_source_branch": True,
                "squash_commit_message": commit_title,
            }

        merged = self._api_json(
            "PUT",
            f"merge_requests/{pr_number}/merge",
            payload=merge_payload,
        )

        if self.push_branch and target_branch:
            self._exec_git(["fetch", "origin", target_branch], check=False)

        if isinstance(merged, Mapping):
            for key in ("merge_commit_sha", "squash_commit_sha", "sha"):
                val = merged.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        return "merged"

    def set_commit_status(
        self,
        sha: str,
        state: str,
        context: str,
        description: str = "",
        target_url: str | None = None,
    ) -> None:
        """Publish a GitLab commit status via `/projects/<id>/statuses/<sha>`."""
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
