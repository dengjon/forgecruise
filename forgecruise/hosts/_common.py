"""Shared HTTP, Git remote, GIT_ASKPASS, secret redaction, and CI log utilities for Git hosts."""

from __future__ import annotations

import contextlib
import email.utils
import errno
import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from forgecruise.config import (
    ENV_GITHUB_APP_PRIVATE_KEY,
    ENV_GITHUB_APP_PRIVATE_KEY_B64,
    ENV_GITHUB_APP_PRIVATE_KEY_PATH,
    ApprovalPolicyConfig,
)
from forgecruise.models import PullRequestInfo, PullRequestState
from forgecruise.workspace import GitRepoLocks, build_sanitized_env

SubprocessFn = Callable[..., subprocess.CompletedProcess[str]]

DEFAULT_HTTP_TIMEOUT_SEC = 30
DEFAULT_HTTP_MAX_BYTES = 16 * 1024 * 1024
DEFAULT_HTTP_ERROR_MAX_BYTES = 64 * 1024
DEFAULT_HTTP_RETRY_ATTEMPTS = 3
DEFAULT_HTTP_RETRY_BASE_DELAY_SEC = 0.5
MAX_HTTP_RETRY_DELAY_SEC = 30.0
DEFAULT_GIT_TIMEOUT_SEC = 120

_TRANSIENT_HTTP_STATUSES: frozenset[int] = frozenset({429, 502, 503, 504})
_SAFE_RETRY_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})
_PRE_CONNECT_ERRNOS: frozenset[int] = frozenset(
    {
        errno.ECONNREFUSED,
        errno.ENETUNREACH,
        errno.EHOSTUNREACH,
        errno.EHOSTDOWN,
        errno.ENETDOWN,
        errno.EADDRNOTAVAIL,
    }
)
_TRANSIENT_POST_CONNECT_ERRNOS: frozenset[int] = frozenset(
    {
        errno.ECONNRESET,
        errno.ECONNABORTED,
        errno.EPIPE,
        errno.ETIMEDOUT,
    }
)
_PROXY_TUNNEL_RETRYABLE_RE = re.compile(
    r"^tunnel connection failed:\s*(?:429|502|503|504)\b",
    re.IGNORECASE,
)
_FILESYSTEM_OSERRORS: tuple[type[OSError], ...] = (
    FileNotFoundError,
    PermissionError,
    IsADirectoryError,
    NotADirectoryError,
    FileExistsError,
)
_HTTP_TRANSPORT_EXCEPTIONS: tuple[type[BaseException], ...] = (
    urllib.error.URLError,
    TimeoutError,
    OSError,
    http.client.HTTPException,
)
_SENSITIVE_REDIRECT_HEADERS: frozenset[str] = frozenset(
    {"authorization", "private-token", "cookie", "proxy-authorization"}
)
_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_COMMON_SECRET_RE = re.compile(
    r"(?:"
    r"PRIVATE-TOKEN:\s*\S+"
    r"|Bearer\s+[A-Za-z0-9._\-+/=]{6,}"
    r"|Basic\s+[A-Za-z0-9._\-+/=]{6,}"
    r"|gh[pousr]_[A-Za-z0-9_]{10,}"
    r"|github_pat_[A-Za-z0-9_]{10,}"
    r"|gl(?:pat|rt|dt|cbt|oas|ft)-[A-Za-z0-9_\-]{6,}"
    r"|ATBB[A-Za-z0-9_\-]{6,}"
    r"|ATCTT[A-Za-z0-9_\-=]{6,}"
    r"|BBDC-[A-Za-z0-9_\-]{6,}"
    r"|(?:https?|ssh)://[^/\s:@]+:[^/\s@]+@"
    r")",
    re.IGNORECASE,
)

_CI_SECTION_ANCHOR_RE = re.compile(
    r"(?:={3,}\s*(?:FAILURES|ERRORS)\s*={3,}|short test summary info)",
    re.IGNORECASE,
)
_CI_SECTION_BOUNDARY_RE = re.compile(r"={3,}\s*[A-Za-z0-9 _-]+\s*={3,}")
_CI_TRACEBACK_ANCHOR_RE = re.compile(r"Traceback \(most recent call last\):")
_CI_LINE_ANCHOR_RE = re.compile(r"(?:(?:^|[\s\t])FAILED\s+|##\[error\])")

_ASKPASS_SCRIPT = (
    "#!/bin/sh\n"
    'case "$1" in\n'
    "  *Username*|*username*) printf '%s\\n' \"${FC_GIT_USERNAME:-}\" ;;\n"
    "  *) printf '%s\\n' \"${FC_GIT_PASSWORD:-}\" ;;\n"
    "esac\n"
)

HOST_NETWORK_ENV_ALLOW: frozenset[str] = frozenset(
    {
        "ALL_PROXY",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "NO_PROXY",
        "REQUESTS_CA_BUNDLE",
        "SSL_CERT_FILE",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_DIRS",
        "XDG_CONFIG_HOME",
        "XDG_DATA_DIRS",
        "XDG_DATA_HOME",
        "XDG_RUNTIME_DIR",
        "all_proxy",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
)

HOST_SSH_ENV_ALLOW: frozenset[str] = frozenset(
    {
        "GIT_SSH_COMMAND",
        "SSH_AGENT_PID",
        "SSH_AUTH_SOCK",
    }
)

_PRIVATE_KEY_ENV_KEYS: frozenset[str] = frozenset(
    {
        ENV_GITHUB_APP_PRIVATE_KEY,
        ENV_GITHUB_APP_PRIVATE_KEY_B64,
        ENV_GITHUB_APP_PRIVATE_KEY_PATH,
    }
)


class GitHostError(RuntimeError):
    """Raised when Git host CLI, HTTP API, authentication, or remote Git operations fail."""


class _HttpTransportError(GitHostError):
    """Transport-level HTTP failure carrying affirmative hop-0 pre-send proof."""

    def __init__(self, message: str, *, pre_send_first_hop: bool = False) -> None:
        super().__init__(message)
        self.pre_send_first_hop = pre_send_first_hop


@dataclass
class _RequestPhaseTracker:
    """Mutable per-request lifecycle state proving hop-0 pre-send connection failures."""

    redirect_count: int = 0
    connect_attempts: int = 0
    in_connect: bool = False
    connect_failed_pre_send: bool = False
    origin_send_started: bool = False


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


def validate_http_url(url: str) -> urllib.parse.SplitResult:
    """Validate that `url` uses an explicit `http` or `https` scheme with a hostname."""
    cleaned = url.strip()
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        raise GitHostError(
            f"Blocked unsafe URL scheme or host in {url!r}; only http:// and https:// are allowed"
        )
    return parsed


def _effective_origin(parsed: urllib.parse.SplitResult) -> tuple[str, str, int]:
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    return scheme, host, port


def _strip_sensitive_headers(req: urllib.request.Request) -> None:
    for header_map in (req.headers, req.unredirected_hdrs):
        for key in list(header_map):
            if key.lower() in _SENSITIVE_REDIRECT_HEADERS:
                del header_map[key]


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler enforcing http/https whitelist and stripping auth on cross-origin hops."""

    def __init__(self, tracker: _RequestPhaseTracker | None = None) -> None:
        super().__init__()
        self._tracker = tracker

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        if self._tracker is not None:
            self._tracker.redirect_count += 1
        orig_parsed = validate_http_url(req.full_url)
        resolved_newurl = urllib.parse.urljoin(req.full_url, newurl)
        new_parsed = validate_http_url(resolved_newurl)

        redirected = super().redirect_request(req, fp, code, msg, headers, resolved_newurl)
        if redirected is None:
            return None

        orig_scheme, orig_host, orig_port = _effective_origin(orig_parsed)
        new_scheme, new_host, new_port = _effective_origin(new_parsed)
        same_host_port = (orig_host, orig_port) == (new_host, new_port)
        downgraded_scheme = orig_scheme == "https" and new_scheme != "https"
        if not same_host_port or downgraded_scheme:
            _strip_sensitive_headers(redirected)
        return redirected


class _TrackedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection subclass tracking hop-0 connection setup vs origin send."""

    def __init__(
        self,
        host: str,
        *args: Any,
        tracker: _RequestPhaseTracker,
        **kwargs: Any,
    ) -> None:
        super().__init__(host, *args, **kwargs)
        self._tracker = tracker

    def connect(self) -> None:
        self._tracker.connect_attempts += 1
        self._tracker.in_connect = True
        self._tracker.connect_failed_pre_send = False
        try:
            super().connect()
        except BaseException:
            if (
                self._tracker.redirect_count == 0
                and self._tracker.connect_attempts == 1
                and not self._tracker.origin_send_started
            ):
                self._tracker.connect_failed_pre_send = True
            raise
        finally:
            self._tracker.in_connect = False

    def send(self, data: Any) -> None:
        if self.sock is None and self.auto_open:
            self.connect()
        if not self._tracker.in_connect:
            self._tracker.origin_send_started = True
            self._tracker.connect_failed_pre_send = False
        super().send(data)


class _TrackedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection subclass tracking hop-0 connection setup vs origin send."""

    def __init__(
        self,
        host: str,
        *args: Any,
        tracker: _RequestPhaseTracker,
        **kwargs: Any,
    ) -> None:
        super().__init__(host, *args, **kwargs)
        self._tracker = tracker

    def connect(self) -> None:
        self._tracker.connect_attempts += 1
        self._tracker.in_connect = True
        self._tracker.connect_failed_pre_send = False
        try:
            super().connect()
        except BaseException:
            if (
                self._tracker.redirect_count == 0
                and self._tracker.connect_attempts == 1
                and not self._tracker.origin_send_started
            ):
                self._tracker.connect_failed_pre_send = True
            raise
        finally:
            self._tracker.in_connect = False

    def send(self, data: Any) -> None:
        if self.sock is None and self.auto_open:
            self.connect()
        if not self._tracker.in_connect:
            self._tracker.origin_send_started = True
            self._tracker.connect_failed_pre_send = False
        super().send(data)


class _TrackedHTTPHandler(urllib.request.HTTPHandler):
    """HTTPHandler binding each connection to a per-request `_RequestPhaseTracker`."""

    def __init__(self, tracker: _RequestPhaseTracker, debuglevel: int = 0) -> None:
        super().__init__(debuglevel=debuglevel)
        self._tracker = tracker

    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(self._make_connection, req)

    def _make_connection(
        self,
        host: str,
        **kwargs: Any,
    ) -> _TrackedHTTPConnection:
        return _TrackedHTTPConnection(host, tracker=self._tracker, **kwargs)


class _TrackedHTTPSHandler(urllib.request.HTTPSHandler):
    """HTTPSHandler binding each connection to a per-request `_RequestPhaseTracker`."""

    def __init__(
        self,
        tracker: _RequestPhaseTracker,
        debuglevel: int = 0,
        context: ssl.SSLContext | None = None,
    ) -> None:
        super().__init__(debuglevel=debuglevel, context=context)
        self._tracker = tracker
        self._ssl_context = context

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(self._make_connection, req, context=self._ssl_context)

    def _make_connection(
        self,
        host: str,
        **kwargs: Any,
    ) -> _TrackedHTTPSConnection:
        return _TrackedHTTPSConnection(host, tracker=self._tracker, **kwargs)


def _unwrap_transport_cause(exc: BaseException) -> BaseException | str | None:
    """Unwrap up to 4 hops of GitHostError / URLError wrappers to a root transport cause."""
    current: BaseException = exc
    for _ in range(4):
        if isinstance(current, GitHostError):
            if current.__cause__ is None:
                return None
            current = current.__cause__
            continue
        if isinstance(current, urllib.error.HTTPError):
            return None
        if isinstance(current, urllib.error.URLError):
            reason = current.reason
            if isinstance(reason, BaseException):
                current = reason
                continue
            if isinstance(reason, str):
                return reason
            return None
        return current
    if isinstance(current, (GitHostError, urllib.error.URLError)):
        return None
    return current


def _is_pre_connect_transport_error(exc: BaseException) -> bool:
    """Return True if `exc` is an allowlisted pre-connect / proxy-tunnel transport error."""
    err = _unwrap_transport_cause(exc)
    if err is None:
        return False
    if isinstance(err, str):
        return bool(_PROXY_TUNNEL_RETRYABLE_RE.match(err.strip()))
    if isinstance(err, (ssl.SSLCertVerificationError, ssl.SSLError, *_FILESYSTEM_OSERRORS)):
        return False
    if isinstance(err, socket.gaierror):
        return err.errno == socket.EAI_AGAIN
    if isinstance(err, ConnectionRefusedError):
        return True
    if isinstance(err, OSError):
        if err.errno in _PRE_CONNECT_ERRNOS:
            return True
        if _PROXY_TUNNEL_RETRYABLE_RE.match(str(err).strip()):
            return True
    return False


def _is_transient_transport_error(exc: BaseException) -> bool:
    """Return True if `exc` is a retryable transport failure for safe read-only methods."""
    if _is_pre_connect_transport_error(exc):
        return True
    err = _unwrap_transport_cause(exc)
    if err is None or isinstance(err, str):
        return False
    if isinstance(err, ssl.SSLCertVerificationError):
        return False
    if isinstance(err, ssl.SSLError):
        return isinstance(err, ssl.SSLEOFError)
    if isinstance(err, _FILESYSTEM_OSERRORS):
        return False
    if isinstance(err, socket.gaierror):
        return False
    if isinstance(
        err,
        (
            TimeoutError,
            ConnectionResetError,
            ConnectionAbortedError,
            BrokenPipeError,
            http.client.IncompleteRead,
            http.client.BadStatusLine,
        ),
    ):
        return True
    if isinstance(err, OSError):
        return err.errno in _TRANSIENT_POST_CONNECT_ERRNOS
    return False


def _is_retryable_transport_error(
    exc: BaseException,
    *,
    method: str,
    is_default_http: bool,
) -> bool:
    """Gate transport retries by HTTP method safety and affirmative hop-0 pre-send proof."""
    if method.strip().upper() in _SAFE_RETRY_METHODS:
        return _is_transient_transport_error(exc)
    return (
        is_default_http and isinstance(exc, _HttpTransportError) and exc.pre_send_first_hop is True
    )


def read_bounded_bytes(stream: Any, max_bytes: int) -> bytes:
    """Incrementally read up to `max_bytes` from a binary HTTP response stream."""
    if stream is None or max_bytes <= 0:
        return b""
    chunks: list[bytes] = []
    remaining = max_bytes
    chunk_size = 65536
    while remaining > 0:
        piece = stream.read(min(chunk_size, remaining))
        if not piece:
            break
        chunks.append(piece)
        remaining -= len(piece)
    return b"".join(chunks)


def default_http_request(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: int,
    *,
    max_bytes: int = DEFAULT_HTTP_MAX_BYTES,
) -> HttpResponse:
    """Execute a scheme-validated, redirect-hardened, byte-bounded stdlib HTTP request."""
    validate_http_url(url)
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    tracker = _RequestPhaseTracker()
    redirect_handler = _SafeRedirectHandler(tracker=tracker)
    http_handler = _TrackedHTTPHandler(tracker)
    https_handler = _TrackedHTTPSHandler(tracker)
    opener = urllib.request.build_opener(redirect_handler, http_handler, https_handler)
    try:
        resp = opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        err_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        limit = min(max_bytes, DEFAULT_HTTP_ERROR_MAX_BYTES)
        try:
            err_body = read_bounded_bytes(exc.fp, limit) if exc.fp is not None else b""
        except _HTTP_TRANSPORT_EXCEPTIONS as read_exc:
            if isinstance(read_exc, http.client.IncompleteRead) and isinstance(
                read_exc.partial, bytes
            ):
                err_body = read_exc.partial[: max(0, limit)]
            else:
                err_body = b""
        finally:
            with contextlib.suppress(Exception):
                exc.close()
        return HttpResponse(status=status, body=err_body, headers=err_headers)
    except _HTTP_TRANSPORT_EXCEPTIONS as exc:
        pre_send_first_hop = (
            tracker.connect_failed_pre_send
            and tracker.redirect_count == 0
            and tracker.connect_attempts == 1
            and not tracker.origin_send_started
            and _is_pre_connect_transport_error(exc)
        )
        raise _HttpTransportError(
            f"HTTP request failed ({method}): {exc}",
            pre_send_first_hop=pre_send_first_hop,
        ) from exc

    try:
        with resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()} if resp.headers else {}
            payload = read_bounded_bytes(resp, max_bytes)
            return HttpResponse(status=int(resp.status), body=payload, headers=resp_headers)
    except _HTTP_TRANSPORT_EXCEPTIONS as exc:
        raise _HttpTransportError(
            f"HTTP request failed ({method}): {exc}",
            pre_send_first_hop=False,
        ) from exc


def parse_retry_after_seconds(raw_value: str | None) -> float | None:
    """Parse an HTTP `Retry-After` header (delta-seconds or HTTP-date) into bounded seconds."""
    if not raw_value:
        return None
    stripped = raw_value.strip()
    if not stripped:
        return None
    try:
        seconds = float(stripped)
        if seconds < 0:
            return 0.0
        return min(seconds, MAX_HTTP_RETRY_DELAY_SEC)
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(stripped)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        delta = (dt - datetime.now(UTC)).total_seconds()
        return min(max(0.0, delta), MAX_HTTP_RETRY_DELAY_SEC)
    except (TypeError, ValueError, OverflowError):
        return None


def execute_http_with_retry(
    http_fn: HttpRequestFn,
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: int,
    *,
    max_attempts: int = DEFAULT_HTTP_RETRY_ATTEMPTS,
    base_delay_sec: float = DEFAULT_HTTP_RETRY_BASE_DELAY_SEC,
    sleep_fn: Callable[[float], None] | None = None,
    max_bytes: int | None = None,
) -> HttpResponse:
    """Invoke `http_fn` with scheme validation, byte cap, and bounded status/transport retries."""
    validate_http_url(url)
    attempts = max(1, int(max_attempts))
    effective_max_bytes = DEFAULT_HTTP_MAX_BYTES if max_bytes is None else max(0, int(max_bytes))
    effective_sleep = time.sleep if sleep_fn is None else sleep_fn
    is_default_http = http_fn is default_http_request

    last_resp: HttpResponse | None = None
    for attempt in range(attempts):
        try:
            if is_default_http:
                resp = default_http_request(
                    method,
                    url,
                    headers,
                    body,
                    timeout,
                    max_bytes=effective_max_bytes,
                )
            else:
                resp = http_fn(method, url, headers, body, timeout)
                if max_bytes is not None and len(resp.body) > effective_max_bytes:
                    resp = HttpResponse(
                        status=resp.status,
                        body=resp.body[:effective_max_bytes],
                        headers=resp.headers,
                    )
        except (
            GitHostError,
            urllib.error.URLError,
            TimeoutError,
            OSError,
            http.client.HTTPException,
        ) as exc:
            if attempt + 1 < attempts and _is_retryable_transport_error(
                exc,
                method=method,
                is_default_http=is_default_http,
            ):
                delay = min(max(0.0, base_delay_sec) * (2**attempt), MAX_HTTP_RETRY_DELAY_SEC)
                if delay > 0:
                    effective_sleep(delay)
                continue
            raise

        last_resp = resp
        if resp.status not in _TRANSIENT_HTTP_STATUSES or attempt + 1 >= attempts:
            return resp

        retry_after: float | None = None
        if resp.status == 429:
            for key, val in resp.headers.items():
                if key.lower() == "retry-after":
                    retry_after = parse_retry_after_seconds(val)
                    break
        delay = (
            retry_after
            if retry_after is not None
            else min(max(0.0, base_delay_sec) * (2**attempt), MAX_HTTP_RETRY_DELAY_SEC)
        )
        if delay > 0:
            effective_sleep(delay)

    assert last_resp is not None
    return last_resp


def validate_commit_sha(sha: str) -> str:
    """Validate that a commit SHA is a strict 7-64 character hexadecimal string."""
    cleaned = sha.strip()
    if not cleaned:
        raise GitHostError("Commit SHA cannot be empty when setting commit status")
    if not _COMMIT_SHA_RE.match(cleaned):
        raise GitHostError(f"Invalid commit SHA {sha!r}: expected 7-64 hexadecimal characters")
    return cleaned


def normalize_ignored_pending_contexts(contexts: Iterable[str] | None) -> frozenset[str]:
    """Normalize exact commit-status context keys whose pending state may be ignored."""
    if not contexts:
        return frozenset()
    normalized: set[str] = set()
    for item in contexts:
        if isinstance(item, str):
            cleaned = item.strip()
            if cleaned:
                normalized.add(cleaned)
    return frozenset(normalized)


def scrub_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    """Redact known tokens, credentials, and URL-embedded passwords from diagnostics."""
    cleaned = text
    for secret in secrets:
        if not secret:
            continue
        cleaned = cleaned.replace(secret, "[REDACTED]")
        quoted = urllib.parse.quote(secret, safe="")
        if quoted and quoted != secret:
            cleaned = cleaned.replace(quoted, "[REDACTED]")

    def _redact_match(match: re.Match[str]) -> str:
        raw = match.group(0).lower()
        if raw.startswith("ssh://"):
            return "ssh://[REDACTED]@"
        if raw.startswith(("http://", "https://")):
            return "https://[REDACTED]@"
        return "[REDACTED]"

    cleaned = _COMMON_SECRET_RE.sub(_redact_match, cleaned)
    return cleaned


@dataclass(frozen=True)
class NormalizedReviewerVerdict:
    """Provider-neutral reviewer/participant verdict with canonical actor identifiers."""

    actors: tuple[str, ...]
    approved: bool = False
    blocking_veto: bool = False
    is_bot: bool = False
    ambiguous_actor: bool = False


def expand_bot_identities(bot_names: Iterable[str]) -> frozenset[str]:
    """Expand configured bot names into lowercase canonical forms (bare slug and `<slug>[bot]`)."""
    expanded: set[str] = set()
    for raw in bot_names:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip().lower()
        if not cleaned:
            continue
        expanded.add(cleaned)
        if cleaned.startswith("app/") and len(cleaned) > 4:
            slug = cleaned[4:]
            expanded.add(slug)
            if not slug.endswith("[bot]"):
                expanded.add(f"{slug}[bot]")
        elif cleaned.endswith("[bot]") and len(cleaned) > 5:
            slug = cleaned[:-5]
            expanded.add(slug)
            expanded.add(f"app/{slug}")
        else:
            expanded.add(f"{cleaned}[bot]")
            expanded.add(f"app/{cleaned}")
    return frozenset(expanded)


def approval_time_floor(created: Any, approvals: Iterable[Any] = ()) -> datetime | None:
    """Return the latest individually qualifying approval time, or PR creation if undated."""

    def parse(value: Any) -> datetime | None:
        try:
            if type(value) is int:  # Bitbucket Server createdDate is epoch milliseconds.
                return datetime.fromtimestamp(value / 1000, UTC)
            if isinstance(value, str):
                stamp = datetime.fromisoformat(value)
                if stamp.tzinfo is not None:
                    return stamp.astimezone(UTC)
        except (ValueError, OverflowError, OSError):
            pass
        return None

    return max(
        (stamp for value in approvals if (stamp := parse(value)) is not None),
        default=parse(created),
    )


def qualifying_approval_dates(
    entries: Iterable[Mapping[str, Any]],
    *,
    date_key: str | None,
    history: Callable[[], Iterable[tuple[Any, Any]]],
    actor_key: str = "id",
) -> Iterable[Any]:
    """Supplement undated, currently qualifying votes with matching host approval events."""
    undated: set[int | str] = set()
    for entry in entries:
        value = entry.get(date_key) if date_key else None
        if approval_time_floor(value) is not None:
            yield value
            continue
        actor = entry["user"].get(actor_key)
        if type(actor) in (int, str) and str(actor).strip():
            undated.add(actor)
    if undated:
        # Unavailable history cannot prove freshness. Keep other dated votes intact.
        with contextlib.suppress(GitHostError):
            for user, date in history():
                if isinstance(user, Mapping):
                    actor = user.get(actor_key)
                    if type(actor) in (int, str) and actor in undated:
                        yield date


def evaluate_pr_approval(
    verdicts: Iterable[NormalizedReviewerVerdict],
    *,
    policy: ApprovalPolicyConfig | None = None,
    bot_identities: Iterable[str] = (),
    evidence_complete: bool = True,
) -> bool:
    """Evaluate PR approval deterministically from normalized canonical reviewer verdicts.

    Invariants:
    - Any active blocking veto fails closed (`False`), regardless of `authorized_approvers`
      or `ignore_bot_approvers`.
    - Truncated/incomplete review evidence (`evidence_complete=False`) fails closed (`False`).
    - Positive approvals with missing, empty, or ambiguous canonical actors never qualify.
    - When `ignore_bot_approvers=True`, provider-marked bots (`is_bot=True`) and configured bot
      identities (`policy.bot_accounts` + `bot_identities` in bare and `<slug>[bot]` forms)
      are excluded.
    - When `authorized_approvers` is non-empty, only listed canonical actors (case-insensitive)
      satisfy the approval gate.
    """
    effective_policy = policy if policy is not None else ApprovalPolicyConfig()
    verdict_list = list(verdicts)

    for verdict in verdict_list:
        if verdict.blocking_veto:
            return False

    if not evidence_complete:
        return False

    raw_authorized = effective_policy.authorized_approvers
    if raw_authorized:
        if any(not isinstance(item, str) or not item.strip() for item in raw_authorized):
            return False
        authorized_set: frozenset[str] | None = frozenset(
            item.strip().lower() for item in raw_authorized
        )
    else:
        authorized_set = None

    bot_set = (
        expand_bot_identities((*effective_policy.bot_accounts, *bot_identities))
        if effective_policy.ignore_bot_approvers
        else frozenset()
    )

    for verdict in verdict_list:
        if not verdict.approved or verdict.ambiguous_actor:
            continue
        canonical_actors = tuple(
            actor.strip().lower()
            for actor in verdict.actors
            if isinstance(actor, str) and actor.strip()
        )
        if not canonical_actors:
            continue
        if effective_policy.ignore_bot_approvers and (
            verdict.is_bot or any(actor in bot_set for actor in canonical_actors)
        ):
            continue
        if authorized_set is not None and not any(
            actor in authorized_set for actor in canonical_actors
        ):
            continue
        return True

    return False


def truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate `text` to at most `max_bytes` UTF-8 bytes without splitting characters."""
    if max_bytes <= 0 or not text:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def tail_utf8(text: str, max_bytes: int) -> str:
    """Return the last `max_bytes` UTF-8 bytes of `text` aligned cleanly to UTF-8 boundaries."""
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


def redact_ci_log(raw_log: str, *, extra_secrets: Iterable[str] = ()) -> str:
    """Strip ANSI escapes, normalize line endings, and redact secrets from CI log text."""
    cleaned = _ANSI_ESCAPE_RE.sub("", raw_log).replace("\r\n", "\n").replace("\r", "\n")
    return scrub_secrets(cleaned, extra_secrets)


def bound_ci_log(raw_log: str, *, max_bytes: int, extra_secrets: Iterable[str] = ()) -> str:
    """Build a deterministic UTF-8 byte-bounded excerpt prioritizing failures and tail context."""
    if max_bytes <= 0:
        return ""
    cleaned = redact_ci_log(raw_log, extra_secrets=extra_secrets).strip()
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
            return marker + tail_utf8(cleaned, max_bytes - marker_len)
        return tail_utf8(cleaned, max_bytes)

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
        return truncate_utf8(focused_text, max_bytes)

    tail_budget = min(max(max_bytes // 3, 256), max_bytes - tail_sep_bytes - 32)
    focused_budget = max_bytes - tail_budget - tail_sep_bytes
    focused_part = truncate_utf8(focused_text, focused_budget).rstrip()
    remaining_for_tail = max_bytes - len(focused_part.encode("utf-8")) - tail_sep_bytes
    tail_part = tail_utf8(cleaned, max(0, remaining_for_tail)).strip()

    if not tail_part or focused_part.endswith(tail_part):
        return truncate_utf8(focused_part, max_bytes)
    if not focused_part:
        return truncate_utf8(tail_part, max_bytes)
    return truncate_utf8(f"{focused_part}{tail_sep}{tail_part}", max_bytes)


def is_http_remote(remote_url: str | None) -> bool:
    """Return True if `remote_url` uses `http://` or `https://`."""
    if not remote_url:
        return False
    lowered = remote_url.strip().lower()
    return lowered.startswith("https://") or lowered.startswith("http://")


def is_non_http_remote(remote_url: str | None) -> bool:
    """Return True if `remote_url` is set and is not an `http(s)://` URL."""
    if not remote_url:
        return False
    return not is_http_remote(remote_url)


def build_host_subprocess_env(
    base_env: Mapping[str, str] | None = None,
    *,
    extra_allow: Iterable[str] = (),
    extra_env: Mapping[str, str] | None = None,
    strip_keys: Iterable[str] = (),
    allow_ssh: bool = False,
) -> dict[str, str]:
    """Build a sanitized environment for host Git/CLI subprocesses without leaking secrets."""
    source = dict(os.environ) if base_env is None else dict(base_env)
    for key in _PRIVATE_KEY_ENV_KEYS:
        source.pop(key, None)
    for key in strip_keys:
        source.pop(key, None)

    allow_set = set(HOST_NETWORK_ENV_ALLOW) | set(extra_allow)
    if allow_ssh:
        allow_set |= set(HOST_SSH_ENV_ALLOW)
    for key in _PRIVATE_KEY_ENV_KEYS:
        allow_set.discard(key)
    for key in strip_keys:
        allow_set.discard(key)

    merged_extra: dict[str, str] = {"GCM_INTERACTIVE": "never"}
    if extra_env:
        for key, val in extra_env.items():
            if key in _PRIVATE_KEY_ENV_KEYS or key in strip_keys:
                continue
            merged_extra[key] = val

    env = build_sanitized_env(
        base_env=source,
        extra_allow=allow_set,
        extra_env=merged_extra,
    )
    for key in _PRIVATE_KEY_ENV_KEYS:
        env.pop(key, None)
    for key in strip_keys:
        env.pop(key, None)
    return env


def run_host_git(
    repo_root: Path,
    args: list[str],
    *,
    git_bin: str = "git",
    runner_fn: SubprocessFn | None = None,
    base_env: Mapping[str, str] | None = None,
    extra_allow: Iterable[str] = (),
    extra_env: Mapping[str, str] | None = None,
    strip_env_keys: Iterable[str] = (),
    askpass_creds: tuple[str, str] | None = None,
    credential_helper: str | None = None,
    allow_ssh: bool = False,
    secrets: Iterable[str] = (),
    timeout_sec: int = DEFAULT_GIT_TIMEOUT_SEC,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Execute a sanitized, hook-disabled, timeout-bounded remote Git command.

    Always sets `-c core.hooksPath=/dev/null` and `-c gc.auto=0`. When `askpass_creds` or
    `credential_helper` is supplied, resets `-c credential.helper=` first so host/global
    credential helpers cannot override bot authentication.
    """
    exec_fn = runner_fn or subprocess.run
    prefix = [
        git_bin,
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "gc.auto=0",
        "-c",
        "protocol.ext.allow=never",
    ]
    extra_allow_set = set(extra_allow)
    extra_env_dict = dict(extra_env or {})

    if askpass_creds is not None:
        username, password = askpass_creds
        extra_allow_set.add("GIT_ASKPASS")
        extra_env_dict["FC_GIT_USERNAME"] = username
        extra_env_dict["FC_GIT_PASSWORD"] = password
        with tempfile.TemporaryDirectory(prefix="fc-git-askpass-") as tmp_dir:
            askpass_file = Path(tmp_dir) / "askpass.sh"
            fd = os.open(askpass_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(_ASKPASS_SCRIPT)
            extra_env_dict["GIT_ASKPASS"] = str(askpass_file)
            env = build_host_subprocess_env(
                base_env=base_env,
                extra_allow=extra_allow_set,
                extra_env=extra_env_dict,
                strip_keys=strip_env_keys,
                allow_ssh=False,
            )
            cmd = [*prefix, "-c", "credential.helper=", *args]
            proc = _invoke_git_subprocess(
                exec_fn, cmd, cwd=repo_root, env=env, timeout_sec=timeout_sec, secrets=secrets
            )
    else:
        env = build_host_subprocess_env(
            base_env=base_env,
            extra_allow=extra_allow_set,
            extra_env=extra_env_dict,
            strip_keys=strip_env_keys,
            allow_ssh=allow_ssh,
        )
        if credential_helper:
            cmd = [
                *prefix,
                "-c",
                "credential.helper=",
                "-c",
                f"credential.helper={credential_helper}",
                *args,
            ]
        else:
            cmd = [*prefix, *args]
        proc = _invoke_git_subprocess(
            exec_fn, cmd, cwd=repo_root, env=env, timeout_sec=timeout_sec, secrets=secrets
        )

    if check and proc.returncode != 0:
        detail = scrub_secrets(
            proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}",
            secrets,
        )
        raise GitHostError(f"Git operation failed ({' '.join(args[:2])}): {detail}")
    return proc


def _invoke_git_subprocess(
    exec_fn: SubprocessFn,
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_sec: int,
    secrets: Iterable[str],
) -> subprocess.CompletedProcess[str]:
    try:
        return exec_fn(
            cmd,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        detail = scrub_secrets(f"Git command timed out after {timeout_sec}s", secrets)
        raise GitHostError(detail) from exc


def check_branch_arg(branch: str) -> None:
    from forgecruise.models import validate_git_branch_name

    try:
        if validate_git_branch_name(branch) != branch:
            raise ValueError("Invalid whitespace in branch")
    except ValueError as exc:
        raise GitHostError(str(exc)) from exc


def ensure_remote_branch(
    *,
    repo_root: Path,
    branch_name: str,
    base_branch: str,
    push_branch: bool,
    repo_locks: GitRepoLocks,
    run_git: Callable[..., subprocess.CompletedProcess[str]],
    secrets: Iterable[str] = (),
) -> str:
    """Atomically ensure `branch_name` exists from `base_branch`, always fetching fresh refs."""
    check_branch_arg(branch_name)
    check_branch_arg(base_branch)
    with repo_locks.git_admin():
        can_trust_remote_ref = True
        if push_branch:
            fetch_branch = run_git(["fetch", "origin", branch_name], check=False)
            can_trust_remote_ref = fetch_branch.returncode == 0

        if can_trust_remote_ref:
            existing = run_git(
                ["rev-parse", "--verify", f"refs/remotes/origin/{branch_name}"],
                check=False,
            )
            if existing.returncode == 0 and existing.stdout.strip():
                return existing.stdout.strip()

        if push_branch:
            run_git(["fetch", "origin", base_branch], check=False)

        base_sha: str | None = None
        for ref in (f"refs/remotes/origin/{base_branch}", f"refs/heads/{base_branch}"):
            proc = run_git(["rev-parse", "--verify", ref], check=False)
            if proc.returncode == 0 and proc.stdout.strip():
                base_sha = proc.stdout.strip()
                break

        if base_sha is None:
            raise GitHostError(f"Base branch {base_branch!r} not found in {repo_root}")

        if not push_branch:
            run_git(["branch", branch_name, base_sha], check=False)
            return base_sha

        push_proc = run_git(
            ["push", "origin", f"{base_sha}:refs/heads/{branch_name}"],
            check=False,
        )
        fetch_proc = run_git(["fetch", "origin", branch_name], check=False)
        ref_proc = run_git(
            ["rev-parse", "--verify", f"refs/remotes/origin/{branch_name}"],
            check=False,
        )
        if push_proc.returncode != 0:
            if fetch_proc.returncode == 0 and ref_proc.returncode == 0 and ref_proc.stdout.strip():
                return ref_proc.stdout.strip()
            detail = scrub_secrets(
                push_proc.stderr.strip()
                or push_proc.stdout.strip()
                or f"exit {push_proc.returncode}",
                secrets,
            )
            raise GitHostError(
                f"Failed to provision remote branch {branch_name!r} from {base_branch!r}: {detail}"
            )

        if fetch_proc.returncode == 0 and ref_proc.returncode == 0 and ref_proc.stdout.strip():
            return ref_proc.stdout.strip()
        return base_sha


def check_refresh_target(
    pr: PullRequestInfo | None, number: int, branch_name: str, target_branch: str, head_sha: str
) -> None:
    """Publish final evidence only on the original open PR and verified revision."""
    if (
        pr is None
        or pr.state != PullRequestState.OPEN
        or pr.number != number
        or pr.branch_name != branch_name
        or pr.target_branch != target_branch
        or pr.head_sha != head_sha
    ):
        raise GitHostError(f"PR #{number} disappeared or changed before report refresh")


def push_remote_branch(
    *,
    branch_name: str,
    head_sha: str,
    force_push: bool,
    push_branch: bool,
    repo_locks: GitRepoLocks,
    run_git: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Push `branch_name` under `git_admin()` lock, fetching before checking remote tip."""
    check_branch_arg(branch_name)
    if not push_branch:
        return
    refspec = f"refs/heads/{branch_name}:refs/heads/{branch_name}"
    with repo_locks.git_admin():
        if force_push:
            run_git(["push", "--force-with-lease", "origin", refspec], check=True)
            return
        fetch_proc = run_git(["fetch", "origin", branch_name], check=False)
        remote_sha = ""
        if fetch_proc.returncode == 0:
            remote_proc = run_git(
                ["rev-parse", "--verify", f"refs/remotes/origin/{branch_name}"],
                check=False,
            )
            remote_sha = remote_proc.stdout.strip() if remote_proc.returncode == 0 else ""
        if not head_sha or remote_sha != head_sha:
            run_git(["push", "origin", refspec], check=True)
