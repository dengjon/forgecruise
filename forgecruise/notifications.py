"""Non-fatal asynchronous EventNotifier and hardened Webhook, CLI, and Orca Bot sinks."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from forgecruise.ade.orca import OrcaCLIClient, OrcaCLIError, extract_bot_item_id
from forgecruise.config import (
    NOTIFICATION_EVENT_TYPES,
    SENSITIVE_ENV_KEYS,
    CommandSinkConfig,
    OrcaBotSinkConfig,
    WebhookSinkConfig,
    validate_webhook_sink_url,
)
from forgecruise.models import RunRecord, RuntimeEvent, utc_now_iso
from forgecruise.ports import NotificationEvent
from forgecruise.projections import redact_text
from forgecruise.workspace import build_sanitized_env, run_subprocess_bounded

logger = logging.getLogger(__name__)

MAX_SUMMARY_CHARS = 500
MAX_SPEC_OWNER_CHARS = 128
MAX_WEBHOOK_RESPONSE_BYTES = 8192
NOTIFICATION_QUEUE_MAXSIZE = 256

_URL_WITH_QUERY_OR_FRAGMENT_RE = re.compile(r"(https?://[^\s?#]+)[?#][^\s]*", re.IGNORECASE)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")


def sanitize_url_for_log(url: str) -> str:
    """Strip credentials, query strings, and fragments from a URL before logging."""
    try:
        parsed = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return "<invalid-url>"
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port_part = f":{parsed.port}" if parsed.port is not None else ""
    except ValueError:
        port_part = ""
    scheme = parsed.scheme.lower() or "http"
    path = parsed.path or ""
    return f"{scheme}://{host}{port_part}{path}"


def sanitize_pr_url(raw: str | None) -> str | None:
    """Return a clean PR URL without query strings, fragments, or embedded credentials."""
    if not raw or not raw.strip():
        return None
    cleaned = _URL_WITH_QUERY_OR_FRAGMENT_RE.sub(r"\1", raw.strip())
    cleaned = redact_text(cleaned)
    cleaned = _CONTROL_CHAR_RE.sub("", cleaned).strip()
    return cleaned or None


def sanitize_notification_summary(
    raw: str,
    *,
    secret_values: Sequence[str] = (),
    max_chars: int = MAX_SUMMARY_CHARS,
) -> str:
    """Redact secrets, strip URL query strings, normalize whitespace, and bound length."""
    text = raw or ""
    for secret in sorted(
        (s for s in secret_values if isinstance(s, str) and len(s) >= 4),
        key=len,
        reverse=True,
    ):
        if secret in text:
            text = text.replace(secret, "[REDACTED]")
    text = _URL_WITH_QUERY_OR_FRAGMENT_RE.sub(r"\1", text)
    text = redact_text(text)
    text = _CONTROL_CHAR_RE.sub(" ", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return f"{text[: max_chars - 3].rstrip()}..."


def sanitize_spec_owner(
    raw: str | None,
    *,
    secret_values: Sequence[str] = (),
    max_chars: int = MAX_SPEC_OWNER_CHARS,
) -> str | None:
    """Redact secrets, strip control characters, normalize whitespace, and bound `spec_owner`."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw
    for secret in sorted(
        (s for s in secret_values if isinstance(s, str) and len(s) >= 4),
        key=len,
        reverse=True,
    ):
        if secret in text:
            text = text.replace(secret, "[REDACTED]")
    text = redact_text(text)
    text = _CONTROL_CHAR_RE.sub("", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if not text:
        return None
    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return f"{text[: max_chars - 3].rstrip()}..."


def sanitize_notification_event(
    event: NotificationEvent,
    *,
    secret_values: Sequence[str] = (),
) -> NotificationEvent:
    """Return an immutable `NotificationEvent` with bounded, redacted summary, PR URL & owner."""
    return NotificationEvent(
        event_type=event.event_type,
        project_id=event.project_id,
        spec_id=event.spec_id,
        run_id=event.run_id,
        gate=event.gate,
        severity=event.severity,
        summary=sanitize_notification_summary(event.summary, secret_values=secret_values),
        pr_url=sanitize_pr_url(event.pr_url),
        timestamp=event.timestamp,
        dedupe_key=event.dedupe_key,
        spec_owner=sanitize_spec_owner(event.spec_owner, secret_values=secret_values),
    )


def map_runtime_event_to_notification(
    project_id: str,
    event: RuntimeEvent,
    *,
    run: RunRecord | None = None,
    spec_owner: str | None = None,
) -> NotificationEvent | None:
    """Map committed SQLite events (`run.needs_human`, `run.merged`, `run.aborted`) cleanly."""
    ev_type = event.event_type
    if ev_type not in {"run.needs_human", "run.merged", "run.aborted"}:
        return None

    payload = event.payload if isinstance(event.payload, dict) else {}
    raw_pr_url = payload.get("pr_url")
    pr_url = (
        str(raw_pr_url).strip()
        if isinstance(raw_pr_url, str) and raw_pr_url.strip()
        else (run.pr_url if run is not None else None)
    )
    gate: str | None = None
    severity: Literal["info", "warning", "error"]
    dedupe_key: str

    if ev_type == "run.needs_human":
        raw_gate = payload.get("gate")
        if isinstance(raw_gate, str) and raw_gate.strip():
            gate = raw_gate.strip()
        elif run is not None and run.needs_human_gate is not None:
            gate = run.needs_human_gate.value
        severity = (
            "warning"
            if gate
            in {
                "spec_review_required",
                "awaiting_pr_approval",
                "research_decision_required",
                None,
            }
            else "error"
        )
        pause_rev = payload.get("pause_revision")
        rev_suffix = f":{pause_rev}" if isinstance(pause_rev, int) else ""
        dedupe_key = (
            f"run.needs_human:{project_id}:{event.spec_id or ''}:"
            f"{event.run_id or ''}:{gate or ''}{rev_suffix}"
        )
        default_msg = f"{event.spec_id or 'Run'} needs human attention ({gate or 'gate'})."
    elif ev_type == "run.merged":
        severity = "info"
        dedupe_key = f"run.merged:{project_id}:{event.spec_id or ''}:{event.run_id or ''}"
        default_msg = f"{event.spec_id or 'Run'} merged."
    else:
        severity = "error"
        dedupe_key = f"run.aborted:{project_id}:{event.spec_id or ''}:{event.run_id or ''}"
        default_msg = f"{event.spec_id or 'Run'} aborted."

    raw_summary = event.message.strip() if event.message and event.message.strip() else default_msg
    raw_spec_owner = spec_owner if isinstance(spec_owner, str) and spec_owner.strip() else None
    return NotificationEvent(
        event_type=ev_type,
        project_id=project_id,
        spec_id=event.spec_id,
        run_id=event.run_id,
        gate=gate,
        severity=severity,
        # Only the destination notifier knows the configured secrets. Preserve the
        # complete message and spec_owner until it can redact before normalization
        # and truncation.
        summary=raw_summary,
        pr_url=sanitize_pr_url(pr_url),
        timestamp=event.created_at or utc_now_iso(),
        dedupe_key=dedupe_key,
        spec_owner=raw_spec_owner,
    )


def build_queue_stalled_event(
    project_id: str,
    *,
    dispatchable_spec_ids: Sequence[str],
    stalled_sec: float,
    timestamp: str | None = None,
) -> NotificationEvent:
    """Build a synthetic daemon-level `scheduler.queue_stalled` `NotificationEvent`."""
    count = len(dispatchable_spec_ids)
    preview = ", ".join(list(dispatchable_spec_ids)[:5])
    suffix = f" ({preview}{', ...' if count > 5 else ''})" if preview else ""
    summary = (
        f"Queue stalled for project {project_id}: {count} dispatchable spec(s) idle for "
        f"{int(max(0.0, stalled_sec))}s with 0 in-flight runs{suffix}."
    )
    return NotificationEvent(
        event_type="scheduler.queue_stalled",
        project_id=project_id,
        spec_id=None,
        run_id=None,
        gate=None,
        severity="warning",
        summary=sanitize_notification_summary(summary),
        pr_url=None,
        timestamp=timestamp or utc_now_iso(),
        dedupe_key=f"scheduler.queue_stalled:{project_id}",
        spec_owner=None,
    )


@runtime_checkable
class NotificationSink(Protocol):
    """Individual synchronous notification delivery target invoked on the worker thread."""

    name: str

    def deliver(self, event: NotificationEvent) -> None:
        """Deliver `event` to the underlying target."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail-closed redirect handler rejecting all 3xx redirects."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise urllib.error.HTTPError(
            req.full_url, code, f"HTTP redirect disabled ({code})", headers, fp
        )


def _build_hardened_http_opener() -> urllib.request.OpenerDirector:
    """Construct a stdlib opener with redirects and implicit proxy overrides disabled."""
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler(),
    )


class WebhookSink:
    """Hardened HTTPS/loopback outbound webhook sink with HMAC-SHA256 signing."""

    def __init__(
        self,
        config: WebhookSinkConfig,
        *,
        env: Mapping[str, str] | None = None,
        opener: urllib.request.OpenerDirector | None = None,
    ) -> None:
        validate_webhook_sink_url(
            config.url,
            allow_insecure_http=config.allow_insecure_http,
            err_cls=ValueError,
        )
        self.config = config
        self.name = config.name or f"webhook:{sanitize_url_for_log(config.url)}"
        self._env = env
        self._opener = opener if opener is not None else _build_hardened_http_opener()
        self._safe_url_label = sanitize_url_for_log(config.url)

    def deliver(self, event: NotificationEvent) -> None:
        """Sign and POST canonical JSON bytes with bounded read, no redirects, no proxy."""
        body_bytes = json.dumps(
            event.to_dict(),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")

        headers: dict[str, str] = {
            **self.config.headers,
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "ForgeCruise-Notifier",
            "X-ForgeCruise-Event": event.event_type,
        }

        if self.config.secret_env:
            source = os.environ if self._env is None else self._env
            secret = source.get(self.config.secret_env, "").strip()
            if not secret:
                # Fail closed: NEVER fall back to unsigned delivery.
                logger.warning(
                    "Webhook sink %s skipped delivery: secret env %r is unset or empty.",
                    self.name,
                    self.config.secret_env,
                )
                return
            digest = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
            headers["X-ForgeCruise-Signature-256"] = f"sha256={digest}"

        req = urllib.request.Request(
            self.config.url,
            data=body_bytes,
            headers=headers,
            method="POST",
        )
        try:
            with self._opener.open(req, timeout=self.config.timeout_sec) as resp:
                status = getattr(resp, "status", None)
                if status is None and hasattr(resp, "getcode"):
                    status = resp.getcode()
                with contextlib.suppress(Exception):
                    resp.read(MAX_WEBHOOK_RESPONSE_BYTES)
                if status is not None and not (200 <= int(status) < 300):
                    logger.warning(
                        "Webhook sink %s (%s) returned HTTP %s.",
                        self.name,
                        self._safe_url_label,
                        int(status),
                    )
        except urllib.error.HTTPError as exc:
            logger.warning(
                "Webhook sink %s (%s) delivery failed with HTTP %s.",
                self.name,
                self._safe_url_label,
                exc.code,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            logger.warning(
                "Webhook sink %s (%s) delivery failed (%s).",
                self.name,
                self._safe_url_label,
                type(exc).__name__,
            )


class CommandSink:
    """Hardened local command sink executing absolute paths with sanitized env and stdin JSON."""

    def __init__(
        self,
        config: CommandSinkConfig,
        *,
        cwd: Path,
        extra_forbidden_env_keys: Sequence[str] = (),
        base_env: Mapping[str, str] | None = None,
    ) -> None:
        exe = Path(config.argv[0])
        if not exe.is_absolute():
            raise ValueError(f"CommandSink argv[0] must be an absolute path: {config.argv[0]!r}")
        self.config = config
        self.name = config.name or f"command:{exe.name}"
        self._cwd = cwd.expanduser().resolve()
        self._extra_forbidden_env_keys = frozenset(
            k.strip() for k in extra_forbidden_env_keys if isinstance(k, str) and k.strip()
        )
        self._base_env = dict(base_env) if base_env is not None else None

    def _build_env(self) -> dict[str, str]:
        source = dict(os.environ) if self._base_env is None else dict(self._base_env)
        for key in SENSITIVE_ENV_KEYS | self._extra_forbidden_env_keys:
            source.pop(key, None)
        clean = build_sanitized_env(base_env=source, include_engine_python=False)
        for key in SENSITIVE_ENV_KEYS | self._extra_forbidden_env_keys:
            clean.pop(key, None)
        return clean

    def deliver(self, event: NotificationEvent) -> None:
        """Invoke executable directly (no shell) with bounded timeout and JSON on stdin."""
        exe = Path(self.config.argv[0])
        if not exe.is_file() or not os.access(exe, os.X_OK):
            logger.warning(
                "Command sink %s skipped delivery: %s is not an executable file.",
                self.name,
                exe,
            )
            return

        self._cwd.mkdir(parents=True, exist_ok=True)
        stdin_payload = json.dumps(event.to_dict(), sort_keys=True, ensure_ascii=False) + "\n"
        env = self._build_env()
        res = run_subprocess_bounded(
            self.config.argv,
            cwd=self._cwd,
            env=env,
            timeout_sec=self.config.timeout_sec,
            stdin_text=stdin_payload,
        )
        if res.timed_out:
            logger.warning(
                "Command sink %s timed out after %gs.",
                self.name,
                self.config.timeout_sec,
            )
        elif res.returncode != 0:
            logger.warning(
                "Command sink %s exited with status %d.",
                self.name,
                res.returncode,
            )


class OrcaBotSink:
    """Non-fatal Orca Bot item notification sink scoped strictly to owned/configured items."""

    def __init__(
        self,
        config: OrcaBotSinkConfig,
        *,
        client: OrcaCLIClient | None = None,
    ) -> None:
        self.config = config
        self.name = config.name or f"orca_bot:{config.bot_name}"
        self.client = client or OrcaCLIClient(
            cli_bin=config.cli_bin,
            environment=config.environment,
            command_timeout_sec=max(5, int(config.timeout_sec)),
        )
        self._tracked_items: dict[tuple[str, str], str] = {}

    @property
    def tracked_items(self) -> dict[tuple[str, str], str]:
        """Return a snapshot of in-memory tracked `(project_id, spec_id) -> item_id` entries."""
        return dict(self._tracked_items)

    def _tracking_key(self, event: NotificationEvent) -> tuple[str, str]:
        return (event.project_id, event.spec_id or "__queue__")

    def _item_title(self, event: NotificationEvent) -> str:
        if event.spec_id:
            return f"[{event.project_id}] {event.spec_id}"
        return f"[{event.project_id}] Queue stalled"

    def _resolve_item_id(self, event: NotificationEvent, *, create_if_missing: bool) -> str | None:
        if self.config.item_id:
            return self.config.item_id
        key = self._tracking_key(event)
        existing = self._tracked_items.get(key)
        if existing:
            return existing
        if not create_if_missing:
            return None
        payload = self.client.bot_item_add(
            title=self._item_title(event),
            bot_name=self.config.bot_name,
            status="in-progress",
            description=event.summary,
            link=event.pr_url,
            timeout_sec=int(self.config.timeout_sec),
        )
        created_id = extract_bot_item_id(payload)
        if created_id:
            self._tracked_items[key] = created_id
        return created_id

    def deliver(self, event: NotificationEvent) -> None:
        """Map ForgeCruise events to `orca bot item` subcommands non-fatally."""
        timeout = int(self.config.timeout_sec)
        try:
            if event.event_type in {"run.needs_human", "scheduler.queue_stalled"}:
                target_id = self._resolve_item_id(event, create_if_missing=True)
                if not target_id:
                    logger.warning(
                        "OrcaBotSink %s could not resolve or create item for %s.",
                        self.name,
                        event.event_type,
                    )
                    return
                comment = event.summary
                if event.pr_url:
                    comment = sanitize_notification_summary(f"{comment} ({event.pr_url})")
                self.client.bot_item_set(
                    target_id,
                    status="needs-you",
                    comment=comment,
                    timeout_sec=timeout,
                )
            elif event.event_type == "run.merged":
                # Only close a preconfigured or tracked item; NEVER touch unrelated items.
                target_id = self._resolve_item_id(event, create_if_missing=False)
                if not target_id:
                    return
                self.client.bot_item_done(
                    target_id,
                    note=event.summary,
                    timeout_sec=timeout,
                )
                if not self.config.item_id:
                    self._tracked_items.pop(self._tracking_key(event), None)
            elif event.event_type == "run.aborted":
                # Add a status note ONLY on tracked/configured item without closing unrelated ones.
                target_id = self._resolve_item_id(event, create_if_missing=False)
                if not target_id:
                    return
                self.client.bot_item_set(
                    target_id,
                    comment=sanitize_notification_summary(f"Run aborted: {event.summary}"),
                    note=event.summary,
                    timeout_sec=timeout,
                )
        except OrcaCLIError as exc:
            logger.warning(
                "OrcaBotSink %s degraded non-fatally (%s): %s",
                self.name,
                exc.code or "cli_error",
                sanitize_notification_summary(str(exc), max_chars=240),
            )
        except Exception as exc:
            logger.warning(
                "OrcaBotSink %s failed non-fatally (%s).",
                self.name,
                type(exc).__name__,
            )


@dataclass
class SinkRegistration:
    """Registered sink with its event filter and per-sink dedupe window."""

    sink: NotificationSink
    allowed_events: frozenset[str] = field(default_factory=lambda: NOTIFICATION_EVENT_TYPES)
    dedupe_window_sec: int = 300
    _last_sent: dict[str, float] = field(default_factory=dict, repr=False)


class CompositeEventNotifier:
    """Single-worker asynchronous EventNotifier with bounded queue, dedupe, and isolation."""

    def __init__(
        self,
        sinks: Sequence[SinkRegistration],
        *,
        maxsize: int = NOTIFICATION_QUEUE_MAXSIZE,
        secret_values: Sequence[str] = (),
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._registrations = list(sinks)
        self._queue: queue.Queue[NotificationEvent | None] = queue.Queue(maxsize=max(1, maxsize))
        self._secret_values = tuple(s for s in secret_values if isinstance(s, str) and len(s) >= 4)
        self._clock: Callable[[], float] = clock or time.monotonic
        self._state_lock = threading.Lock()
        self._closed = False
        self._dropped_count = 0
        self._worker = threading.Thread(
            target=self._run_worker,
            name="fc-notifier",
            daemon=True,
        )
        self._worker.start()

    @property
    def dropped_count(self) -> int:
        """Return total number of notifications dropped due to queue overflow."""
        with self._state_lock:
            return self._dropped_count

    def notify(self, event: NotificationEvent) -> None:
        """Sanitize and enqueue `event` non-blockingly (drop-newest on overflow)."""
        sanitized = sanitize_notification_event(event, secret_values=self._secret_values)
        try:
            with self._state_lock:
                if self._closed:
                    return
                self._queue.put_nowait(sanitized)
        except queue.Full:
            with self._state_lock:
                self._dropped_count += 1
                dropped = self._dropped_count
            logger.warning(
                "Notification queue full (maxsize=%d); dropped newest %s event (total dropped=%d).",
                self._queue.maxsize,
                sanitized.event_type,
                dropped,
            )

    def _should_skip_dedupe(self, reg: SinkRegistration, dedupe_key: str) -> bool:
        if reg.dedupe_window_sec <= 0 or not dedupe_key:
            return False
        now = self._clock()
        last = reg._last_sent.get(dedupe_key)
        if last is not None and (now - last) < reg.dedupe_window_sec:
            return True
        reg._last_sent[dedupe_key] = now
        if len(reg._last_sent) > 1024:
            cutoff = now - reg.dedupe_window_sec
            reg._last_sent = {k: ts for k, ts in reg._last_sent.items() if ts >= cutoff}
        return False

    def _dispatch_event(self, event: NotificationEvent) -> None:
        for reg in self._registrations:
            if event.event_type not in reg.allowed_events:
                continue
            if self._should_skip_dedupe(reg, event.dedupe_key):
                continue
            try:
                reg.sink.deliver(event)
            except Exception as exc:
                logger.warning(
                    "Notification sink %s raised %s; isolating non-fatally.",
                    reg.sink.name,
                    type(exc).__name__,
                )

    def _run_worker(self) -> None:
        while True:
            with self._state_lock:
                if self._closed and self._queue.empty():
                    return
            item = self._queue.get()
            try:
                if item is None:
                    return
                self._dispatch_event(item)
            finally:
                self._queue.task_done()

    def close(self, timeout_sec: float = 5.0) -> None:
        """Flush queued events up to `timeout_sec`, join worker thread, and log drops."""
        with self._state_lock:
            if not self._closed:
                self._closed = True
                # A full queue already guarantees the worker wakes and checks _closed.
                if self._queue.empty():
                    self._queue.put_nowait(None)

        remaining = max(0.0, timeout_sec)
        if self._worker.is_alive():
            self._worker.join(timeout=remaining)

        dropped = self.dropped_count
        if dropped > 0:
            logger.warning("EventNotifier closed with %d dropped notification(s).", dropped)
