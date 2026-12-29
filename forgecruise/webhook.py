"""Hardened, daemon-hosted, strictly signal-only HMAC-verified Webhook wakeup listener."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import io
import json
import logging
import socket
import threading
import time
import urllib.parse
from collections.abc import Callable
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from forgecruise.config import ConfigError, WebhookProvider, WebhookTriggerConfig

logger = logging.getLogger(__name__)

_GITHUB_WAKE_EVENTS: frozenset[str] = frozenset(
    {
        "pull_request",
        "pull_request_review",
        "push",
        "check_run",
        "check_suite",
        "status",
        "workflow_run",
    }
)

_GITLAB_WAKE_EVENTS: frozenset[str] = frozenset(
    {
        "merge request hook",
        "push hook",
        "pipeline hook",
        "job hook",
        "build hook",
    }
)

_BITBUCKET_SERVER_WAKE_EVENTS: frozenset[str] = frozenset(
    {
        "repo:refs_changed",
        "repo:build_status",
        "pr:opened",
        "pr:modified",
        "pr:from_ref_updated",
        "pr:merged",
        "pr:declined",
        "pr:deleted",
        "pr:approved",
        "pr:reviewer:approved",
        "pr:reviewer:unapproved",
        "pr:reviewer:needs_work",
        "pr:reviewer:updated",
    }
)

_BITBUCKET_CLOUD_WAKE_EVENTS: frozenset[str] = frozenset(
    {
        "repo:push",
        "repo:commit_status_created",
        "repo:commit_status_updated",
        "pullrequest:created",
        "pullrequest:updated",
        "pullrequest:approved",
        "pullrequest:unapproved",
        "pullrequest:changes_request_created",
        "pullrequest:changes_request_removed",
        "pullrequest:fulfilled",
        "pullrequest:rejected",
    }
)

_READ_CHUNK_BYTES = 16384


def parse_webhook_listen(raw: str) -> tuple[str, int]:
    """Parse `--webhook-listen <host:port>` (supporting IPv4, hostname, and `[::1]:port`)."""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ConfigError(
            f"Invalid `--webhook-listen` value {raw!r}; control characters are not allowed."
        )
    cleaned = raw.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise ConfigError(
            f"Invalid `--webhook-listen` value {raw!r}; expected `<host:port>` "
            "(e.g. `127.0.0.1:8788` or `[::1]:8788`)."
        )
    host: str
    port_str: str
    if cleaned.startswith("["):
        end_bracket = cleaned.find("]")
        if end_bracket == -1 or end_bracket + 1 >= len(cleaned) or cleaned[end_bracket + 1] != ":":
            raise ConfigError(
                f"Invalid IPv6 `--webhook-listen` value {raw!r}; expected `[<ipv6>]:<port>`."
            )
        host = cleaned[1:end_bracket].strip()
        port_str = cleaned[end_bracket + 2 :].strip()
    else:
        if ":" not in cleaned:
            raise ConfigError(f"Invalid `--webhook-listen` value {raw!r}; expected `<host:port>`.")
        host, port_str = cleaned.rsplit(":", 1)
        host = host.strip()
        port_str = port_str.strip()
        if ":" in host:
            raise ConfigError(
                f"Invalid IPv6 `--webhook-listen` value {raw!r}; wrap IPv6 host in brackets "
                "like `[::1]:8788`."
            )
    if not host or not port_str or not (port_str.isascii() and port_str.isdigit()):
        raise ConfigError(
            f"Invalid `--webhook-listen` value {raw!r}; expected `<host:port>` with port 0..65535."
        )
    port = int(port_str)
    if not (0 <= port <= 65535):
        raise ConfigError(
            f"Invalid port in `--webhook-listen` {raw!r}; expected integer in 0..65535."
        )
    return host, port


def verify_webhook_signature(
    provider: WebhookProvider,
    headers: Message,
    raw_body: bytes,
    secret: str,
) -> tuple[int, str]:
    """Verify raw-byte provider HMAC/token signature in constant time, rejecting duplicates."""
    secret_bytes = secret.encode("utf-8")
    if provider == "github":
        vals = headers.get_all("X-Hub-Signature-256") or []
        if len(vals) > 1:
            return 400, "Duplicate X-Hub-Signature-256 header"
        if not vals:
            return 401, "Missing X-Hub-Signature-256 header"
        expected = "sha256=" + hmac.new(secret_bytes, raw_body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(vals[0].strip().encode("utf-8"), expected.encode("utf-8")):
            return 401, "Invalid webhook signature"
        return 200, "ok"

    if provider in {"bitbucket_server", "bitbucket_cloud"}:
        primary = headers.get_all("X-Hub-Signature") or []
        compat = headers.get_all("X-Hub-Signature-256") or []
        if len(primary) > 1 or len(compat) > 1 or (primary and compat):
            return 400, "Duplicate signature header"
        if not primary and not compat:
            return 401, "Missing X-Hub-Signature header"
        provided = (primary[0] if primary else compat[0]).strip()
        expected = "sha256=" + hmac.new(secret_bytes, raw_body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
            return 401, "Invalid webhook signature"
        return 200, "ok"

    if provider == "gitlab":
        vals = headers.get_all("X-Gitlab-Token") or []
        if len(vals) > 1:
            return 400, "Duplicate X-Gitlab-Token header"
        if not vals:
            return 401, "Missing X-Gitlab-Token header"
        if not hmac.compare_digest(vals[0].encode("utf-8"), secret_bytes):
            return 401, "Invalid GitLab webhook token"
        return 200, "ok"

    return 400, f"Unsupported provider {provider!r}"


def classify_webhook_event(provider: WebhookProvider, headers: Message) -> tuple[int, bool, str]:
    """Classify provider event header into `(http_status, should_wake, event_name)`."""
    if provider == "github":
        header_name = "X-GitHub-Event"
        accepted = _GITHUB_WAKE_EVENTS
    elif provider == "gitlab":
        header_name = "X-Gitlab-Event"
        accepted = _GITLAB_WAKE_EVENTS
    elif provider == "bitbucket_server":
        header_name = "X-Event-Key"
        accepted = _BITBUCKET_SERVER_WAKE_EVENTS
    elif provider == "bitbucket_cloud":
        header_name = "X-Event-Key"
        accepted = _BITBUCKET_CLOUD_WAKE_EVENTS
    else:
        return 400, False, ""

    vals = headers.get_all(header_name) or []
    if len(vals) > 1:
        return 400, False, ""
    if not vals:
        return 204, False, ""
    event_name = vals[0].strip().lower()
    if event_name in accepted:
        return 202, True, event_name
    return 204, False, event_name


class _BoundedWebhookHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer enforcing bounded concurrency before thread creation."""

    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        provider: WebhookProvider,
        secret: str,
        webhook_path: str,
        max_body_bytes: int,
        max_concurrent_requests: int,
        socket_timeout_sec: float,
        on_verified_event: Callable[[], None],
    ) -> None:
        if ":" in server_address[0]:
            self.address_family = socket.AF_INET6
        else:
            self.address_family = socket.AF_INET
        self.provider: WebhookProvider = provider
        self.secret = secret
        self.webhook_path = webhook_path
        self.max_body_bytes = max_body_bytes
        self.socket_timeout_sec = socket_timeout_sec
        self.on_verified_event = on_verified_event
        self._admission_sem = threading.BoundedSemaphore(max(1, max_concurrent_requests))
        self._threads_lock = threading.Lock()
        self._active_threads: set[threading.Thread] = set()
        super().__init__(server_address, handler_cls)

    def _reject_503(self, request: socket.socket) -> None:
        body = b'{"ok":false,"error":"Too many concurrent webhook requests"}'
        resp = (
            b"HTTP/1.1 503 Service Unavailable\r\n"
            b"Content-Type: application/json\r\n"
            b"Connection: close\r\n" + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
        )
        with contextlib.suppress(OSError):
            request.settimeout(min(1.0, self.socket_timeout_sec))
            request.sendall(resp)
        with contextlib.suppress(Exception):
            self.shutdown_request(request)

    def process_request(self, request: Any, client_address: Any) -> None:
        """Enforce bounded concurrency BEFORE creating a worker thread."""
        if isinstance(request, socket.socket):
            with contextlib.suppress(OSError):
                request.settimeout(self.socket_timeout_sec)
        if not self._admission_sem.acquire(blocking=False):
            if isinstance(request, socket.socket):
                self._reject_503(request)
            else:
                self.shutdown_request(request)
            return

        t = threading.Thread(
            target=self._run_request_thread,
            args=(request, client_address),
            name="fc-webhook-req",
            daemon=True,
        )
        with self._threads_lock:
            self._active_threads.add(t)
        try:
            t.start()
        except Exception:
            with self._threads_lock:
                self._active_threads.discard(t)
            self._admission_sem.release()
            self.shutdown_request(request)
            raise

    def _run_request_thread(self, request: Any, client_address: Any) -> None:
        current = threading.current_thread()
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)
            self._admission_sem.release()
            with self._threads_lock:
                self._active_threads.discard(current)

    def join_active_handlers(self, timeout_sec: float) -> None:
        """Join all active request handler threads up to `timeout_sec`."""
        deadline = time.monotonic() + max(0.0, timeout_sec)
        while True:
            with self._threads_lock:
                threads = list(self._active_threads)
            if not threads:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            for thread in threads:
                slice_timeout = max(0.0, deadline - time.monotonic())
                if slice_timeout <= 0:
                    return
                thread.join(timeout=slice_timeout)


class _DeadlineSocketIO(io.RawIOBase):
    """Raw socket reader enforcing a single cumulative wall-clock deadline across all reads."""

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Connection read deadline exceeded")
        self._sock.settimeout(remaining)
        return self._sock.recv_into(b)


class _WebhookRequestHandler(BaseHTTPRequestHandler):
    """Signal-only HTTP handler enforcing strict framing, deadlines, and HMAC checks."""

    protocol_version = "HTTP/1.1"
    server: _BoundedWebhookHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def setup(self) -> None:
        super().setup()
        self._deadline = time.monotonic() + self.server.socket_timeout_sec
        self.connection.settimeout(self.server.socket_timeout_sec)
        with contextlib.suppress(Exception):
            self.rfile.close()
        self._deadline_rfile = io.BufferedReader(_DeadlineSocketIO(self.connection, self._deadline))
        self.rfile = self._deadline_rfile
        self.close_connection = True

    def handle_one_request(self) -> None:
        try:
            super().handle_one_request()
        except (TimeoutError, ConnectionError, OSError):
            self.close_connection = True

    def _send_json(self, status: int, payload: dict[str, Any] | None) -> None:
        self.close_connection = True
        write_timeout = min(
            self.server.socket_timeout_sec,
            max(0.1, self._deadline - time.monotonic()),
        )
        with contextlib.suppress(OSError):
            self.connection.settimeout(write_timeout)
        if status == 204 or payload is None:
            self.send_response(status)
            self.send_header("Connection", "close")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        with contextlib.suppress(OSError):
            self.wfile.write(body)

    def _reject_method(self) -> None:
        self._send_json(405, {"ok": False, "error": "Method not allowed"})

    do_GET = _reject_method
    do_PUT = _reject_method
    do_DELETE = _reject_method
    do_PATCH = _reject_method
    do_HEAD = _reject_method
    do_OPTIONS = _reject_method

    def _read_exact_bounded(self, content_length: int) -> tuple[int, bytes]:
        if content_length == 0:
            return 200, b""
        buf = bytearray()
        remaining = content_length
        while remaining > 0:
            if (self._deadline - time.monotonic()) <= 0:
                return 408, b""
            to_read = min(_READ_CHUNK_BYTES, remaining)
            try:
                chunk = self._deadline_rfile.read1(to_read)
            except TimeoutError:
                return 408, b""
            except OSError:
                return 400, b""
            if not chunk:
                return 400, b""
            buf.extend(chunk)
            remaining -= len(chunk)
        return 200, bytes(buf)

    def do_POST(self) -> None:  # noqa: N802
        req_path = urllib.parse.urlsplit(self.path).path
        if req_path != self.server.webhook_path:
            self._send_json(404, {"ok": False, "error": "Not found"})
            return

        # 1. Reject Transfer-Encoding (including chunked) fail-closed.
        te_vals = self.headers.get_all("Transfer-Encoding") or []
        if te_vals:
            self._send_json(400, {"ok": False, "error": "Transfer-Encoding is not supported"})
            return

        # 2. Enforce exact single valid Content-Length and max_body_bytes BEFORE reading.
        cl_vals = self.headers.get_all("Content-Length") or []
        if not cl_vals:
            self._send_json(411, {"ok": False, "error": "Content-Length header is required"})
            return
        if len(cl_vals) > 1:
            self._send_json(400, {"ok": False, "error": "Duplicate Content-Length header"})
            return
        cl_raw = cl_vals[0].strip()
        if not (cl_raw.isascii() and cl_raw.isdigit()):
            self._send_json(400, {"ok": False, "error": "Invalid Content-Length header"})
            return
        digits = cl_raw.lstrip("0") or "0"
        limit = self.server.max_body_bytes
        content_length = int(digits) if len(digits) <= len(str(limit)) else limit + 1
        if content_length > limit:
            self._send_json(413, {"ok": False, "error": "Payload exceeds max_body_bytes"})
            return

        # 3. Read exact raw bytes under single cumulative per-connection deadline.
        read_status, raw_body = self._read_exact_bounded(content_length)
        if read_status != 200:
            err = "Request body read timed out" if read_status == 408 else "Incomplete request body"
            self._send_json(read_status, {"ok": False, "error": err})
            return

        # 4. Constant-time raw-byte signature verification (rejects duplicate headers).
        sig_status, sig_msg = verify_webhook_signature(
            self.server.provider,
            self.headers,
            raw_body,
            self.server.secret,
        )
        if sig_status != 200:
            self._send_json(sig_status, {"ok": False, "error": sig_msg})
            return

        # 5. Event-class filtering: PR/MR/push/build-status wake; ping/irrelevant -> 204.
        ev_status, should_wake, _ev_name = classify_webhook_event(
            self.server.provider,
            self.headers,
        )
        if ev_status == 400:
            self._send_json(400, {"ok": False, "error": "Duplicate event header"})
            return
        if not should_wake:
            self._send_json(204, None)
            return

        # 6. Strictly signal-only wakeup (zero SQLite writes, zero Git calls, zero decisions).
        self.server.on_verified_event()
        self._send_json(202, {"ok": True, "wakeup": True})


class WebhookWakeupServer:
    """Daemon-owned, signal-only webhook wakeup server with debounce coalescing."""

    def __init__(
        self,
        config: WebhookTriggerConfig,
        *,
        secret: str,
        on_wakeup: Callable[[], None] | None = None,
    ) -> None:
        if not config.provider:
            raise ConfigError("WebhookWakeupServer requires a configured provider.")
        clean_secret = secret.strip()
        if not clean_secret:
            raise ConfigError("WebhookWakeupServer requires a non-empty runtime secret.")
        self.config = config
        self._provider: WebhookProvider = config.provider
        self._secret = clean_secret
        self._on_wakeup = on_wakeup
        self._debounce_lock = threading.Lock()
        self._debounce_timer: threading.Timer | None = None
        self._stopped = False
        self._started = False
        self._server: _BoundedWebhookHTTPServer | None = None
        self._serve_thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        """Return True while the HTTP server accept loop is running."""
        return self._started and not self._stopped and self._server is not None

    @property
    def bound_host(self) -> str:
        if self._server is not None:
            return str(self._server.server_address[0])
        return self.config.bind_host

    @property
    def bound_port(self) -> int:
        if self._server is not None:
            return int(self._server.server_address[1])
        return int(self.config.bind_port)

    @property
    def url(self) -> str:
        host = self.bound_host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.bound_port}{self.config.path}"

    def bind_wakeup(self, on_wakeup: Callable[[], None]) -> None:
        """Bind or replace the signal-only wakeup callback before `start()`."""
        with self._debounce_lock:
            self._on_wakeup = on_wakeup

    def _invoke_wakeup_locked(self) -> None:
        if self._stopped:
            return
        cb = self._on_wakeup
        if cb is not None:
            with contextlib.suppress(Exception):
                cb()

    def _fire_debounced_wakeup(self) -> None:
        with self._debounce_lock:
            self._debounce_timer = None
            self._invoke_wakeup_locked()

    def _schedule_wakeup(self) -> None:
        with self._debounce_lock:
            if self._stopped:
                return
            if self.config.debounce_sec <= 0.0:
                self._invoke_wakeup_locked()
                return
            if self._debounce_timer is None:
                timer = threading.Timer(self.config.debounce_sec, self._fire_debounced_wakeup)
                timer.daemon = True
                self._debounce_timer = timer
                timer.start()

    def start(self) -> None:
        """Bind the listening socket and start the accept loop thread."""
        with self._debounce_lock:
            if self._started:
                return
            self._stopped = False

        server = _BoundedWebhookHTTPServer(
            (self.config.bind_host, int(self.config.bind_port)),
            _WebhookRequestHandler,
            provider=self._provider,
            secret=self._secret,
            webhook_path=self.config.path,
            max_body_bytes=int(self.config.max_body_bytes),
            max_concurrent_requests=int(self.config.max_concurrent_requests),
            socket_timeout_sec=float(self.config.socket_timeout_sec),
            on_verified_event=self._schedule_wakeup,
        )
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="fc-webhook-server",
            daemon=True,
        )
        try:
            thread.start()
        except BaseException:
            server.server_close()
            raise
        self._server = server
        self._serve_thread = thread
        self._started = True

    def stop(self, timeout_sec: float = 5.0) -> None:
        """Stop accepting connections, cancel debounce timers, and join active handlers."""
        deadline = time.monotonic() + max(0.0, float(timeout_sec))
        with self._debounce_lock:
            self._stopped = True
            timer = self._debounce_timer
            self._debounce_timer = None
            if timer is not None:
                timer.cancel()

        server = self._server
        serve_thread = self._serve_thread
        self._server = None
        self._serve_thread = None
        self._started = False

        if server is not None:
            with contextlib.suppress(Exception):
                server.shutdown()
            with contextlib.suppress(Exception):
                server.server_close()

        if serve_thread is not None and serve_thread.is_alive():
            serve_thread.join(timeout=max(0.0, deadline - time.monotonic()))

        if server is not None:
            server.join_active_handlers(max(0.0, deadline - time.monotonic()))
