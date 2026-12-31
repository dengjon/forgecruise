"""Unit tests for EventNotifier sinks, committed-event polling, and WebhookWakeupServer."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
import yaml
from forgecruise.ade.orca import OrcaCLIClient
from forgecruise.config import (
    CommandSinkConfig,
    ConfigError,
    HostKind,
    LocalOverridesConfig,
    NotificationConfig,
    OrcaBotSinkConfig,
    OrcaConfig,
    ProjectConfig,
    RunnerKind,
    WebhookSinkConfig,
    WebhookTriggerConfig,
    WorkspaceConfig,
    load_config,
    load_local_overrides,
    load_workspace_config,
    load_workspace_project_context,
    local_overrides_path,
    project_config_path,
    save_config,
    save_workspace_config,
    workspace_config_path,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.factory import build_event_notifier, build_webhook_wakeup_server
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    NeedsHumanGate,
    RunPhase,
    SpecKind,
    SpecStatus,
)
from forgecruise.notifications import (
    MAX_SUMMARY_CHARS,
    CommandSink,
    CompositeEventNotifier,
    OrcaBotSink,
    SinkRegistration,
    WebhookSink,
    sanitize_notification_summary,
)
from forgecruise.ports import EventNotifier, NotificationEvent
from forgecruise.runners.mock import MockRunner, MockScenario
from forgecruise.scheduler import ConcurrentScheduler, ScheduledProject
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.webhook import (
    MAX_WAKEUP_HINTS,
    WebhookWakeupHint,
    WebhookWakeupServer,
    canonical_repo_url_key,
    extract_webhook_wakeup_hint,
    normalize_webhook_repo_url,
    parse_webhook_listen,
)
from forgecruise.workspace import GitWorktreeSandbox
from forgecruise.workspace_daemon import WorkspaceDaemon
from pydantic import ValidationError

# ----------------------------------------------------------------------
# 1. Machine-local config & layering tests
# ----------------------------------------------------------------------


def test_webhook_rejects_empty_bracketed_host() -> None:
    with pytest.raises(ValidationError, match="bind_host"):
        WebhookTriggerConfig(bind_host=" [] ")
    assert WebhookTriggerConfig(bind_host="[::1]").bind_host == "::1"


@pytest.mark.parametrize("key", ["enabled", "stall_threshold_sec", "dedupe_window_sec"])
def test_null_notification_fields_rejected(tmp_path: Path, key: str) -> None:
    save_workspace_config(tmp_path, WorkspaceConfig())
    sink = {"type": "webhook", "url": "https://example.com", "secret_env": "SIGNING_KEY"}
    local_overrides_path(tmp_path).write_text(
        yaml.safe_dump({"notifications": {key: None, "sinks": [sink]}}), encoding="utf-8"
    )
    with pytest.raises(ConfigError, match=key):
        load_local_overrides(tmp_path)


def test_workspace_notifier_merges_local_orca(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    defaults = ProjectConfig(orca=OrcaConfig(environment="shared", setup_policy="run"))
    save_workspace_config(tmp_path, WorkspaceConfig(defaults=defaults))
    local_overrides_path(tmp_path).write_text(
        yaml.safe_dump({"orca": {"cli_bin": "/local/orca", "environment": "local"}}),
        encoding="utf-8",
    )
    builder = Mock(return_value=None)
    monkeypatch.setattr("forgecruise.workspace_daemon.build_event_notifier", builder)
    WorkspaceDaemon(tmp_path, env={}).run_forever(max_cycles=1, reconcile=False)
    builder.assert_called_once()
    assert builder.call_args.kwargs["orca_config"] == OrcaConfig(
        cli_bin="/local/orca", environment="local", setup_policy="run"
    )


@pytest.mark.parametrize("with_default", [False, True])
def test_workspace_routes_notifications_and_stall_thresholds(
    temp_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    with_default: bool,
) -> None:
    ws = tmp_path / "ws"
    save_workspace_config(ws, WorkspaceConfig(projects_dir="projects"))
    for pid in ("app", "other", "disabled"):
        folder = ws / "projects" / pid
        folder.mkdir(parents=True)
        project_config_path(folder).write_text(yaml.safe_dump({"repo_path": str(temp_repo)}))
    sink = {"type": "webhook", "url": "https://example.test/hook"}
    local: dict[str, Any] = {
        "projects": {
            "app": {"notifications": {"stall_threshold_sec": 120, "sinks": [sink]}},
            "disabled": {"notifications": {"enabled": False}},
        }
    }
    if with_default:
        local["notifications"] = {"stall_threshold_sec": 360, "sinks": [sink]}
    local_overrides_path(ws).write_text(yaml.safe_dump(local))
    app, default = _ListNotifier(), _ListNotifier()

    def build(config: NotificationConfig | None, **kwargs: Any) -> _ListNotifier | None:
        if config is None or not config.enabled:
            return None
        return app if config.stall_threshold_sec == 120 else default

    monkeypatch.setattr("forgecruise.workspace_daemon.build_event_notifier", build)

    def check(scheduler: ConcurrentScheduler) -> None:
        assert scheduler._notifier is not None
        thresholds = {
            p.project_id: scheduler._project_stall_threshold(p) for p in scheduler._projects
        }
        assert thresholds["app"] == 120
        assert thresholds["other"] == (360 if with_default else 600)
        for pid in ("app", "other", "disabled"):
            scheduler._notifier.notify(_sample_event(project_id=pid))

    WorkspaceDaemon(ws, env={}, ensure_repos=False).run_forever(
        max_cycles=1, reconcile=False, on_scheduler_ready=check
    )
    assert [ev.project_id for ev in app.events] == ["app"]
    assert [ev.project_id for ev in default.events] == (["other"] if with_default else [])
    assert app.closed and default.closed == with_default


def test_notifications_and_webhook_trigger_rejected_in_tracked_configs(
    tmp_path: Path,
    temp_repo: Path,
) -> None:
    """`notifications` and `webhook_trigger` must be strictly local.yaml-only."""
    # Single-repo config.yaml rejects notifications and webhook_trigger
    for key, val in (
        ("notifications", {"enabled": True, "sinks": []}),
        ("webhook_trigger", {"enabled": False}),
    ):
        repo = tmp_path / f"single-{key}"
        cfg_file = repo / ".forgecruise" / "config.yaml"
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(
            yaml.safe_dump({"project_name": "demo", key: val}),
            encoding="utf-8",
        )
        with pytest.raises(ConfigError, match=key):
            load_config(repo, env={})

    # workspace.yaml top-level and defaults reject notifications and webhook_trigger
    for key, val in (
        ("notifications", {"enabled": True, "sinks": []}),
        ("webhook_trigger", {"enabled": False}),
    ):
        ws = tmp_path / f"ws-top-{key}"
        ws_file = workspace_config_path(ws)
        ws_file.parent.mkdir(parents=True, exist_ok=True)
        ws_file.write_text(yaml.safe_dump({"projects_dir": "projects", key: val}), encoding="utf-8")
        with pytest.raises(ConfigError, match=key):
            load_workspace_config(ws)

        ws_def = tmp_path / f"ws-def-{key}"
        ws_def_file = workspace_config_path(ws_def)
        ws_def_file.parent.mkdir(parents=True, exist_ok=True)
        ws_def_file.write_text(
            yaml.safe_dump({"projects_dir": "projects", "defaults": {key: val}}),
            encoding="utf-8",
        )
        with pytest.raises(ConfigError, match=key):
            load_workspace_config(ws_def)

    # projects/<id>/config.yaml rejects notifications and webhook_trigger
    ws_proj = tmp_path / "ws-proj-reject"
    save_workspace_config(ws_proj, WorkspaceConfig(projects_dir="projects"))
    proj_dir = ws_proj / "projects" / "app"
    proj_dir.mkdir(parents=True, exist_ok=True)
    for key, val in (
        ("notifications", {"enabled": True, "sinks": []}),
        ("webhook_trigger", {"enabled": False}),
    ):
        project_config_path(proj_dir).write_text(
            yaml.safe_dump({"project_name": "app", "repo_path": str(temp_repo), key: val}),
            encoding="utf-8",
        )
        with pytest.raises(ConfigError, match=key):
            load_workspace_project_context(ws_proj, "app", env={})

    # WorkspaceConfig(defaults=ProjectConfig(...)) rejects explicitly set local-only fields
    with pytest.raises(ConfigError, match="notifications"):
        WorkspaceConfig(defaults=ProjectConfig(notifications=NotificationConfig()))
    with pytest.raises(ConfigError, match="webhook_trigger"):
        WorkspaceConfig(defaults=ProjectConfig(webhook_trigger=WebhookTriggerConfig()))

    # save_config never serializes notifications or webhook_trigger
    single_save = tmp_path / "single-save"
    single_save.mkdir()
    save_config(
        single_save,
        ProjectConfig(
            project_name="saved",
            notifications=NotificationConfig(sinks=[]),
            webhook_trigger=WebhookTriggerConfig(
                enabled=True, provider="github", secret_env="WH_SECRET"
            ),
        ),
    )
    saved_yaml = (single_save / ".forgecruise" / "config.yaml").read_text(encoding="utf-8")
    assert "notifications" not in saved_yaml
    assert "webhook_trigger" not in saved_yaml


def test_webhook_trigger_fail_closed_and_conflicting_project_binds(tmp_path: Path) -> None:
    """Disabled/omitted needs no provider/secret; enabled fails closed; conflicting binds fail."""
    # Disabled/omitted works without provider or secret_env
    disabled = WebhookTriggerConfig()
    assert disabled.enabled is False
    assert disabled.provider is None
    assert disabled.secret_env is None
    assert build_webhook_wakeup_server(disabled, env={}) is None
    assert build_webhook_wakeup_server(None, env={}) is None

    # Enabled requires both provider and secret_env
    with pytest.raises(ValidationError, match="provider"):
        WebhookTriggerConfig(enabled=True, secret_env="WH_SECRET")
    with pytest.raises(ValidationError, match="secret_env"):
        WebhookTriggerConfig(enabled=True, provider="github")

    # Enabled with unset/empty runtime secret fails closed at daemon startup
    enabled_cfg = WebhookTriggerConfig(
        enabled=True,
        provider="github",
        secret_env="FC_TEST_WH_SECRET",
        bind_port=0,
    )
    with pytest.raises(ConfigError, match="FC_TEST_WH_SECRET"):
        build_webhook_wakeup_server(enabled_cfg, env={})
    with pytest.raises(ConfigError, match="FC_TEST_WH_SECRET"):
        build_webhook_wakeup_server(enabled_cfg, env={"FC_TEST_WH_SECRET": "   "})

    server = build_webhook_wakeup_server(enabled_cfg, env={"FC_TEST_WH_SECRET": "s3cr3t"})
    assert isinstance(server, WebhookWakeupServer)

    # Conflicting per-project binds rejected in local.yaml
    with pytest.raises(ConfigError, match="Conflicting `webhook_trigger`"):
        LocalOverridesConfig.model_validate(
            {
                "projects": {
                    "proj-a": {
                        "webhook_trigger": {
                            "enabled": True,
                            "provider": "github",
                            "secret_env": "SEC_A",
                            "bind_port": 9001,
                        }
                    },
                    "proj-b": {
                        "webhook_trigger": {
                            "enabled": True,
                            "provider": "github",
                            "secret_env": "SEC_A",
                            "bind_port": 9002,
                        }
                    },
                }
            }
        )

    with pytest.raises(ConfigError, match="Conflicting `webhook_trigger`"):
        LocalOverridesConfig.model_validate(
            {
                "webhook_trigger": {
                    "enabled": True,
                    "provider": "github",
                    "secret_env": "SEC_A",
                    "bind_port": 9001,
                },
                "projects": {
                    "proj-a": {
                        "webhook_trigger": {
                            "bind_port": 9002,
                        }
                    }
                },
            }
        )

    # Single workspace-level webhook_trigger in local.yaml loads cleanly
    ws = tmp_path / "ws-local-ok"
    save_workspace_config(ws, WorkspaceConfig(projects_dir="projects"))
    local_overrides_path(ws).write_text(
        yaml.safe_dump(
            {
                "webhook_trigger": {
                    "enabled": True,
                    "provider": "gitlab",
                    "secret_env": "GL_WH_SECRET",
                    "bind_host": "127.0.0.1",
                    "bind_port": 9100,
                },
                "notifications": {
                    "stall_threshold_sec": 120,
                    "dedupe_window_sec": 60,
                    "sinks": [
                        {
                            "type": "webhook",
                            "url": "https://hooks.example.com/fc",
                            "secret_env": "NOTIF_SECRET",
                        }
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    loaded = load_local_overrides(ws)
    assert loaded.resolve_webhook_trigger() is not None
    assert loaded.resolve_webhook_trigger().provider == "gitlab"  # type: ignore[union-attr]
    assert loaded.notifications is not None
    assert loaded.notifications.stall_threshold_sec == 120
    assert set(loaded.configured_secret_env_keys()) == {"GL_WH_SECRET", "NOTIF_SECRET"}


def test_parse_webhook_listen_variants() -> None:
    assert parse_webhook_listen("127.0.0.1:8788") == ("127.0.0.1", 8788)
    assert parse_webhook_listen("[::1]:9000") == ("::1", 9000)
    assert parse_webhook_listen("localhost:0") == ("localhost", 0)
    for bad in ("", "127.0.0.1", "::1:8788", "127.0.0.1:99999", "127.0.0.1:abc", "127.0.0.1:80\n"):
        with pytest.raises(ConfigError):
            parse_webhook_listen(bad)


# ----------------------------------------------------------------------
# 2. Hardened Sink & CompositeEventNotifier tests
# ----------------------------------------------------------------------


def _sample_event(
    *,
    event_type: str = "run.needs_human",
    project_id: str = "demo",
    spec_id: str | None = "FIX-001",
    run_id: str | None = "run-001",
    gate: str | None = "awaiting_pr_approval",
    summary: str = "PR #12 ready for approval.",
    pr_url: str | None = "https://github.com/org/repo/pull/12",
    dedupe_key: str = "run.needs_human:demo:FIX-001:run-001:awaiting_pr_approval",
) -> NotificationEvent:
    return NotificationEvent(
        event_type=event_type,
        project_id=project_id,
        spec_id=spec_id,
        run_id=run_id,
        gate=gate,
        severity="warning",
        summary=summary,
        pr_url=pr_url,
        timestamp="2026-12-28T00:00:00Z",
        dedupe_key=dedupe_key,
    )


def test_webhook_sink_url_guards_redirects_hmac_and_fail_closed_secret(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """WebhookSink enforces HTTPS/loopback, no credentials, no redirects, no unsigned fallback."""
    # Reject non-loopback HTTP unless opt-in, and reject embedded credentials
    with pytest.raises(ValidationError, match="https://"):
        WebhookSinkConfig(url="http://hooks.example.com/notify")
    with pytest.raises(ValidationError, match="credentials"):
        WebhookSinkConfig(url="https://user:pass@hooks.example.com/notify")

    # Loopback HTTP and opt-in insecure HTTP are allowed
    assert WebhookSinkConfig(url="http://127.0.0.1:9999/h").url == "http://127.0.0.1:9999/h"
    assert WebhookSinkConfig(url="http://[::1]:9999/h").url == "http://[::1]:9999/h"
    assert WebhookSinkConfig(url="http://localhost:9999/h").url == "http://localhost:9999/h"
    assert (
        WebhookSinkConfig(url="http://hooks.internal/h", allow_insecure_http=True).url
        == "http://hooks.internal/h"
    )

    # Start local loopback capture server supporting 200 and 302 redirect tests
    received: list[tuple[str, dict[str, str], bytes]] = []

    class _CaptureHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            received.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/target")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _CaptureHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        # Implicit proxy env vars must be ignored (ProxyHandler({}))
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")

        # 1. Missing/empty secret_env fails closed (ZERO HTTP requests sent!)
        missing_cfg = WebhookSinkConfig(
            url=f"http://127.0.0.1:{port}/hook?api_key=LEAKME",
            secret_env="MISSING_SIGN_SECRET",
        )
        caplog.clear()
        with caplog.at_level("WARNING"):
            WebhookSink(missing_cfg, env={}).deliver(_sample_event())
        assert received == []
        assert "LEAKME" not in caplog.text
        assert "MISSING_SIGN_SECRET" in caplog.text

        # 2. Signed delivery verifies raw-byte HMAC-SHA256
        secret = "top-secret-hmac-key"
        ok_cfg = WebhookSinkConfig(
            url=f"http://127.0.0.1:{port}/hook",
            secret_env="SIGN_SECRET",
            timeout_sec=5.0,
        )
        ev = _sample_event()
        WebhookSink(ok_cfg, env={"SIGN_SECRET": secret}).deliver(ev)
        assert len(received) == 1
        path, hdrs, raw_body = received[0]
        assert path == "/hook"
        expected_sig = "sha256=" + hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
        assert hmac.compare_digest(hdrs["x-forgecruise-signature-256"], expected_sig)
        assert json.loads(raw_body.decode("utf-8"))["spec_id"] == "FIX-001"

        # 3. Redirects are disabled (302 does NOT follow to /target)
        received.clear()
        redir_cfg = WebhookSinkConfig(
            url=f"http://127.0.0.1:{port}/redirect",
            timeout_sec=5.0,
        )
        WebhookSink(redir_cfg, env={}).deliver(ev)
        assert [item[0] for item in received] == ["/redirect"]
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5.0)


def test_command_sink_absolute_path_sanitized_env_stdin_and_timeout(tmp_path: Path) -> None:
    """CommandSink rejects relative argv[0], strips secrets, passes stdin JSON, bounds timeout."""
    with pytest.raises(ValidationError, match="absolute"):
        CommandSinkConfig(argv=["echo", "hello"])
    with pytest.raises(ValidationError, match="absolute"):
        CommandSinkConfig(argv=["./notify.sh"])

    safe_cwd = tmp_path / "state"
    safe_cwd.mkdir()
    out_file = tmp_path / "captured.json"
    script = tmp_path / "sink_script.py"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "payload = json.loads(sys.stdin.read())\n"
        "data = {\n"
        "  'cwd': os.getcwd(),\n"
        "  'event': payload,\n"
        "  'has_gh_token': 'GH_TOKEN' in os.environ,\n"
        "  'has_wh_secret': 'CUSTOM_WH_SECRET' in os.environ,\n"
        "}\n"
        f"open({str(out_file)!r}, 'w', encoding='utf-8').write(json.dumps(data))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)

    sink = CommandSink(
        CommandSinkConfig(argv=[str(script)], timeout_sec=5.0),
        cwd=safe_cwd,
        extra_forbidden_env_keys=("CUSTOM_WH_SECRET",),
        base_env={
            **os.environ,
            "GH_TOKEN": "ghp_secret_value_123456",
            "CUSTOM_WH_SECRET": "super-secret-wh",
        },
    )
    sink.deliver(_sample_event())

    captured = json.loads(out_file.read_text(encoding="utf-8"))
    assert Path(captured["cwd"]).resolve() == safe_cwd.resolve()
    assert captured["event"]["event_type"] == "run.needs_human"
    assert captured["event"]["spec_id"] == "FIX-001"
    assert captured["has_gh_token"] is False
    assert captured["has_wh_secret"] is False

    # Bounded process-group timeout completes non-fatally
    sleeper = tmp_path / "slow_sink.py"
    sleeper.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n", encoding="utf-8")
    sleeper.chmod(0o755)
    slow_sink = CommandSink(
        CommandSinkConfig(argv=[str(sleeper)], timeout_sec=1.0),
        cwd=safe_cwd,
    )
    t0 = time.monotonic()
    slow_sink.deliver(_sample_event())
    assert (time.monotonic() - t0) < 4.0


def test_orca_bot_sink_item_ownership_and_non_fatal_fallback() -> None:
    """OrcaBotSink tracks owned items, never mutates unrelated items, degrades non-fatally."""
    calls: list[list[str]] = []

    def _fake_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        if argv[1:4] == ["bot", "item", "add"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"ok": True, "result": {"id": 42}}), stderr=""
            )
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"ok": True}), stderr="")

    client = OrcaCLIClient(cli_bin="/usr/local/bin/orca-fake", runner_fn=_fake_runner)
    sink = OrcaBotSink(OrcaBotSinkConfig(bot_name="forge-bot"), client=client)

    # 1. Unrelated spec merge/abort BEFORE any tracked item -> ZERO calls (never touch unrelated!)
    sink.deliver(_sample_event(event_type="run.merged", spec_id="FIX-999", run_id="run-999"))
    sink.deliver(_sample_event(event_type="run.aborted", spec_id="FIX-998", run_id="run-998"))
    assert calls == []

    # 2. run.needs_human creates item (--status in-progress --for bot:forge-bot), sets needs-you
    sink.deliver(_sample_event(event_type="run.needs_human", spec_id="FIX-001"))
    assert len(calls) == 2
    assert calls[0][:4] == ["/usr/local/bin/orca-fake", "bot", "item", "add"]
    assert "--status" in calls[0] and "in-progress" in calls[0]
    assert "--for" in calls[0] and "bot:forge-bot" in calls[0]
    assert calls[1][:5] == ["/usr/local/bin/orca-fake", "bot", "item", "set", "42"]
    assert "--status" in calls[1] and "needs-you" in calls[1]
    assert sink.tracked_items == {("demo", "FIX-001"): "42"}

    # 3. run.aborted for tracked item adds a status note WITHOUT closing item
    calls.clear()
    sink.deliver(_sample_event(event_type="run.aborted", spec_id="FIX-001"))
    assert len(calls) == 1
    assert calls[0][:5] == ["/usr/local/bin/orca-fake", "bot", "item", "set", "42"]
    assert "done" not in calls[0]
    assert sink.tracked_items == {("demo", "FIX-001"): "42"}

    # 4. run.merged for tracked item calls `done 42` and untrack
    calls.clear()
    sink.deliver(_sample_event(event_type="run.merged", spec_id="FIX-001"))
    assert len(calls) == 1
    assert calls[0][:5] == ["/usr/local/bin/orca-fake", "bot", "item", "done", "42"]
    assert sink.tracked_items == {}

    # 5. Unsupported subcommand / missing bot context degrades non-fatally
    def _failing_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            argv,
            1,
            stdout=json.dumps({"ok": False, "error": {"code": "unknown_command", "message": "no"}}),
            stderr="",
        )

    broken_client = OrcaCLIClient(cli_bin="/usr/local/bin/orca-fake", runner_fn=_failing_runner)
    broken_sink = OrcaBotSink(OrcaBotSinkConfig(bot_name="forge-bot"), client=broken_client)
    broken_sink.deliver(_sample_event(event_type="scheduler.queue_stalled", spec_id=None))


def test_composite_notifier_dedupe_overflow_redaction_and_isolation() -> None:
    """CompositeEventNotifier deduplicates per-sink, drops newest on overflow, isolates errors."""
    now = [100.0]
    delivered_a: list[NotificationEvent] = []
    delivered_b: list[NotificationEvent] = []
    gate_block = threading.Event()
    entered_first = threading.Event()

    class _RecordingSink:
        def __init__(self, name: str, bucket: list[NotificationEvent], *, block: bool = False):
            self.name = name
            self._bucket = bucket
            self._block = block

        def deliver(self, event: NotificationEvent) -> None:
            if self._block:
                entered_first.set()
                gate_block.wait(timeout=3.0)
            self._bucket.append(event)

    class _ExplodingSink:
        name = "exploding"

        def deliver(self, event: NotificationEvent) -> None:
            raise RuntimeError("boom-provider-error")

    # Summary redaction + URL query stripping + <= 500 char truncation
    raw = "Failed with Bearer secret_token_xyz123 and https://example.com/cb?token=LEAK#frag " + (
        "x" * 700
    )
    sanitized = sanitize_notification_summary(raw, secret_values=("MY_SECRET_VALUE",))
    assert len(sanitized) <= MAX_SUMMARY_CHARS
    assert "secret_token_xyz123" not in sanitized
    assert "token=LEAK" not in sanitized
    assert "https://example.com/cb" in sanitized

    # Dedupe + error isolation
    notifier = CompositeEventNotifier(
        [
            SinkRegistration(sink=_ExplodingSink(), dedupe_window_sec=60),
            SinkRegistration(sink=_RecordingSink("a", delivered_a), dedupe_window_sec=60),
            SinkRegistration(sink=_RecordingSink("b", delivered_b), dedupe_window_sec=0),
        ],
        secret_values=("MY_SUPER_SECRET",),
        clock=lambda: now[0],
    )
    assert isinstance(notifier, EventNotifier)

    ev1 = _sample_event(summary="Token MY_SUPER_SECRET at https://ci.test/run?auth=123")
    notifier.notify(ev1)
    notifier.notify(ev1)  # deduped for sink a, delivered for sink b
    time.sleep(0.05)
    now[0] += 61.0
    notifier.notify(ev1)  # past dedupe window for sink a
    notifier.close(timeout_sec=5.0)

    assert len(delivered_a) == 2
    assert len(delivered_b) == 3
    assert "MY_SUPER_SECRET" not in delivered_a[0].summary
    assert "auth=123" not in delivered_a[0].summary

    # Queue overflow drops newest and increments dropped_count
    overflow_bucket: list[NotificationEvent] = []
    overflow_notifier = CompositeEventNotifier(
        [SinkRegistration(sink=_RecordingSink("slow", overflow_bucket, block=True))],
        maxsize=2,
    )
    overflow_notifier.notify(_sample_event(dedupe_key="k0"))
    assert entered_first.wait(timeout=2.0)
    for idx in range(1, 10):
        overflow_notifier.notify(_sample_event(dedupe_key=f"k{idx}"))
    overflow_notifier.close(timeout_sec=0)
    overflow_notifier.notify(_sample_event(dedupe_key="late"))
    gate_block.set()
    overflow_notifier.close(timeout_sec=5.0)
    assert not overflow_notifier._worker.is_alive()
    assert overflow_notifier.dropped_count == 7
    assert len(overflow_bucket) == 3


# ----------------------------------------------------------------------
# 3. Committed-event cursor & scheduler.queue_stalled tests
# ----------------------------------------------------------------------


class _ListNotifier:
    """In-memory EventNotifier test double recording events and close calls."""

    def __init__(self) -> None:
        self.events: list[NotificationEvent] = []
        self.closed = False
        self.dropped_count = 0

    def notify(self, event: NotificationEvent) -> None:
        self.events.append(event)

    def close(self, timeout_sec: float = 5.0) -> None:
        self.closed = True


def _build_local_engine(
    repo: Path,
    *,
    scenarios: dict[str, MockScenario] | None = None,
    project_id: str = "demo",
    max_concurrent_runs: int = 2,
) -> tuple[WorkflowEngine, FilesystemSpecStore, RuntimeStore]:
    cfg = ProjectConfig(
        project_name=project_id,
        default_branch="main",
        protected_branches=["main"],
        protected_paths=[".github/", ".forgecruise/"],
        default_verify_cmd=f"{sys.executable} -c 'print(1)'",
        max_concurrent_runs=max_concurrent_runs,
        runner=RunnerKind.MOCK,
        host=HostKind.LOCAL,
    )
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.ensure_dirs()
    store = RuntimeStore(repo / ".forgecruise" / "state" / "runtime.db")
    sandbox = GitWorktreeSandbox(
        repo,
        protected_paths=cfg.protected_paths,
        worktrees_root=repo / ".forgecruise" / "state" / "worktrees",
        state_dir=repo / ".forgecruise" / "state",
        project_id=project_id,
    )
    host = LocalGitAdapter(repo, store)
    runner = MockRunner(scenarios=scenarios or {})
    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=runner,
        host=host,
        project_id=project_id,
    )
    return engine, spec_store, store


def test_event_cursor_retries_without_replaying_history(
    temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, store = _build_local_engine(temp_repo)
    with store:
        store.append_event("run.merged", "old merge", spec_id="FIX-000", run_id="old")
        notifier = _ListNotifier()
        scheduler = ConcurrentScheduler(engine, notifier=notifier)
        watermark = Mock(side_effect=[OSError(), OSError(), store.latest_event_id()])
        monkeypatch.setattr(store, "latest_event_id", watermark)
        scheduler._init_event_cursor(scheduler._projects[0])
        scheduler._poll_committed_events()
        assert not notifier.events and not scheduler._event_cursors
        scheduler._poll_committed_events()
        store.append_event("run.merged", "live merge", spec_id="FIX-001", run_id="live")
        scheduler._poll_committed_events()
        assert [event.spec_id for event in notifier.events] == ["FIX-001"]


def test_interrupted_webhook_stop_still_drains_and_releases(
    temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, store = _build_local_engine(temp_repo)
    notifier = _ListNotifier()
    server = Mock(spec=WebhookWakeupServer)
    server.stop.side_effect = KeyboardInterrupt
    lock = Mock()
    close = Mock(wraps=store.close)
    monkeypatch.setattr(store, "close", close)
    scheduler = ConcurrentScheduler(
        engine, notifier=notifier, webhook_server=server, managed_stores=[store], managed_lock=lock
    )
    drain = Mock(wraps=scheduler._drain_teardown)
    monkeypatch.setattr(scheduler, "_drain_teardown", drain)
    with pytest.raises(KeyboardInterrupt):
        scheduler.run_forever(max_cycles=1)
    drain.assert_called_once()
    assert scheduler._wakeup_pipe is None
    assert notifier.closed
    close.assert_called_once()
    lock.release.assert_called_once()


def test_committed_event_redacts_secret_before_truncation(temp_repo: Path) -> None:
    engine, _, store = _build_local_engine(temp_repo)
    secret = "custom-sensitive-value"
    sink = Mock()
    with store:
        notifier = CompositeEventNotifier([SinkRegistration(sink)], secret_values=[secret])
        scheduler = ConcurrentScheduler(engine, notifier=notifier)
        scheduler._init_event_cursor(scheduler._projects[0])
        try:
            message = "x" * (MAX_SUMMARY_CHARS - 15) + secret + " extra text"
            store.append_event("run.aborted", message, spec_id="FIX-001", run_id="r1")
            scheduler._poll_committed_events()
        finally:
            notifier.close()
    sink.deliver.assert_called_once()
    summary = sink.deliver.call_args.args[0].summary
    assert "custom" not in summary
    assert "[REDACTED]" in summary
    assert len(summary) <= MAX_SUMMARY_CHARS


def test_committed_event_startup_watermark_and_internal_abort(
    temp_repo: Path,
) -> None:
    """Startup watermark skips historical alerts; new needs_human/merged/aborted deliver."""
    engine, spec_store, store = _build_local_engine(temp_repo)
    try:
        # Historical events persisted BEFORE daemon startup must NOT be replayed
        store.append_event("run.merged", "old merge", spec_id="FIX-000", run_id="run-000")
        store.append_event(
            "run.needs_human",
            "old pause",
            spec_id="FIX-000",
            run_id="run-000",
            payload={"gate": "awaiting_pr_approval"},
        )

        # Create a stale lease-expired transient run to verify store.py internal abort event
        stale = store.claim_and_create_run(
            spec_id="FIX-010",
            phase=RunPhase.CODING,
            branch_name="fc/FIX-010-stale",
            target_branch="main",
            max_autofix_rounds=1,
            lease_ttl_sec=-60,
        )
        assert stale is not None

        notifier = _ListNotifier()
        scheduler = ConcurrentScheduler(
            engine,
            interval=0.05,
            notifier=notifier,
        )

        # Emit new events during cycle 1 via fetch_fn
        def _emit_live_events() -> None:
            # Reclaim expired lease -> store.py records committed run.aborted!
            reclaimed = store.claim_and_create_run(
                spec_id="FIX-010",
                phase=RunPhase.CODING,
                branch_name="fc/FIX-010-new",
                target_branch="main",
                max_autofix_rounds=1,
            )
            assert reclaimed is not None
            store.append_event(
                "run.needs_human",
                "PR #7 waiting for approval",
                spec_id="FIX-011",
                run_id="run-011",
                payload={
                    "gate": NeedsHumanGate.AWAITING_PR_APPROVAL.value,
                    "pr_url": "https://github.com/org/repo/pull/7?token=secret",
                },
            )
            store.append_event(
                "run.merged",
                "Merged FIX-012 into main.",
                spec_id="FIX-012",
                run_id="run-012",
            )

        scheduler._fetch_fn = _emit_live_events
        scheduler.run_forever(max_cycles=1)

        assert notifier.closed is True
        types = [ev.event_type for ev in notifier.events]
        assert types == ["run.aborted", "run.needs_human", "run.merged"]
        assert notifier.events[0].run_id == stale.id
        assert notifier.events[1].gate == "awaiting_pr_approval"
        assert notifier.events[1].pr_url == "https://github.com/org/repo/pull/7"
        assert all(ev.spec_id != "FIX-000" for ev in notifier.events)
    finally:
        store.close()


def test_queue_stalled_detection_suppressions_and_reset(
    temp_repo: Path,
    git_repo_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify queue_stalled fires after threshold and suppresses during holds/deps/drain/cap."""
    now = [1000.0]

    def evaluate(scheduler: ConcurrentScheduler) -> None:
        # Exercise real dispatch filtering while simulating a queue that cannot claim work.
        dispatched, selected = scheduler._dispatch_round_robin(
            ordered_projects=scheduler._projects, executor=Mock(), notify_done=Mock()
        )
        assert dispatched == 0
        scheduler._evaluate_queue_stall(selected)

    # 1. Spec with unmet depends_on & spec awaiting spec_review -> SUPPRESSED
    engine, spec_store, store = _build_local_engine(temp_repo)
    monkeypatch.setattr(engine, "claim_spec_run", Mock(return_value=None))
    try:
        s_rev = spec_store.create_spec(
            kind=SpecKind.FEAT,
            slug="needs-spec-review",
            title="Awaiting spec review",
            spec_review=True,
        )
        spec_store.set_status(s_rev.id, SpecStatus.READY)
        s_dep = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="blocked-dep",
            title="Blocked by unmet dep",
            depends_on=[s_rev.id],
        )
        spec_store.set_status(s_dep.id, SpecStatus.READY)
        notifier = _ListNotifier()
        sched = ConcurrentScheduler(
            engine,
            interval=0.05,
            notifier=notifier,
            stall_threshold_sec=60.0,
            clock=lambda: now[0],
        )
        evaluate(sched)
        now[0] += 120.0
        evaluate(sched)
        assert notifier.events == []

        # 2. Add genuinely dispatchable spec -> timer starts at t0 and fires at t0 + 60
        ready_spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="truly-ready",
            title="Ready work",
            spec_review=False,
        )
        spec_store.set_status(ready_spec.id, SpecStatus.READY)
        peer = HandoffEnvelope(
            project_id="demo",
            spec_id=s_dep.id,
            spec_sha="a" * 40,
            executor_host="peer",
            state=HandoffState.RUNNING,
            stage=HandoffStage.DISPATCH,
        )
        with monkeypatch.context() as patch:
            patch.setattr(
                engine.runtime, "read_handoff_envelopes", Mock(return_value={s_dep.id: peer})
            )
            assert engine.inspect_pending_work()
            evaluate(sched)
            now[0] += 120.0
            evaluate(sched)
            assert sched._stall_since == {}
            assert notifier.events == []

        evaluate(sched)  # starts timer at now[0]
        assert notifier.events == []
        now[0] += 59.0
        evaluate(sched)
        assert notifier.events == []
        now[0] += 2.0
        evaluate(sched)
        assert len(notifier.events) == 1
        stalled_ev = notifier.events[0]
        assert stalled_ev.event_type == "scheduler.queue_stalled"
        assert stalled_ev.spec_id is None
        assert stalled_ev.run_id is None
        assert stalled_ev.dedupe_key == "scheduler.queue_stalled:demo"

        # 3. Draining suppresses and resets timer
        notifier.events.clear()
        sched.request_drain()
        now[0] += 100.0
        evaluate(sched)
        assert notifier.events == []
        assert sched._stall_since == {}
        sched._drain_requested = False

        # 4. Global concurrency capacity limit suppresses timer for idle sibling project
        repo_b = git_repo_factory(tmp_path / "repo-b")
        engine_b, _ss_b, store_b = _build_local_engine(repo_b, project_id="proj-b")
        try:
            # Occupy global slot on proj-b via an active transient run
            active_b = store_b.claim_and_create_run(
                spec_id="FIX-001",
                phase=RunPhase.CODING,
                branch_name="fc/FIX-001-b",
                target_branch="main",
                max_autofix_rounds=1,
            )
            assert active_b is not None
            multi_notifier = _ListNotifier()
            multi_sched = ConcurrentScheduler(
                projects=[
                    ScheduledProject(project_id="demo", engine=engine),
                    ScheduledProject(project_id="proj-b", engine=engine_b),
                ],
                global_max_concurrent_runs=1,
                notifier=multi_notifier,
                stall_threshold_sec=60.0,
                clock=lambda: now[0],
            )
            evaluate(multi_sched)
            now[0] += 200.0
            evaluate(multi_sched)
            assert multi_notifier.events == []
        finally:
            store_b.close()

        # 5. Timer resets when dispatchable work empties (spec closed)
        spec_store.set_status(ready_spec.id, SpecStatus.CLOSED)
        sched._stall_since["demo"] = now[0] - 100.0
        evaluate(sched)
        assert "demo" not in sched._stall_since
    finally:
        store.close()


# ----------------------------------------------------------------------
# 4. Hardened signal-only WebhookWakeupServer & lifecycle tests
# ----------------------------------------------------------------------


def _post_raw(
    port: int,
    path: str,
    body: bytes,
    headers: dict[str, str],
) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def _raw_http_exchange(port: int, raw_request: bytes, *, timeout: float = 3.0) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(raw_request)
        chunks: list[bytes] = []
        while True:
            try:
                data = sock.recv(4096)
            except TimeoutError:
                break
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks)


def test_webhook_server_signatures_framing_event_filter_and_debounce() -> None:
    """Verify GitHub/GitLab/Bitbucket signatures, framing errors, event filter, and debounce."""
    secret = "webhook-raw-secret-123"
    body = b'{"action":"opened","number":42}'
    hmac_sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    # 1. GitHub: valid HMAC + wake event -> 202; ping -> 204; bad sig -> 401; dup sig -> 400
    wakeups = threading.Event()
    wake_count = [0]

    def _on_wake() -> None:
        wake_count[0] += 1
        wakeups.set()

    gh_srv = WebhookWakeupServer(
        WebhookTriggerConfig(
            enabled=True,
            provider="github",
            secret_env="S",
            bind_port=0,
            debounce_sec=0.0,
            max_body_bytes=1024,
            socket_timeout_sec=1.0,
        ),
        secret=secret,
        on_wakeup=_on_wake,
    )
    gh_srv.start()
    try:
        port = gh_srv.bound_port

        # Valid pull_request wakes
        status, _ = _post_raw(
            port,
            "/webhook",
            body,
            {"X-Hub-Signature-256": hmac_sig, "X-GitHub-Event": "pull_request"},
        )
        assert status == 202
        assert wakeups.wait(timeout=2.0)
        assert wake_count[0] == 1

        # Valid ping returns 204 without waking
        status, _ = _post_raw(
            port,
            "/webhook",
            body,
            {"X-Hub-Signature-256": hmac_sig, "X-GitHub-Event": "ping"},
        )
        assert status == 204
        assert wake_count[0] == 1

        # Irrelevant event (issues) returns 204 without waking
        status, _ = _post_raw(
            port,
            "/webhook",
            body,
            {"X-Hub-Signature-256": hmac_sig, "X-GitHub-Event": "issues"},
        )
        assert status == 204
        assert wake_count[0] == 1

        # Bad/missing signature -> 401
        status, _ = _post_raw(
            port,
            "/webhook",
            body,
            {"X-Hub-Signature-256": "sha256=deadbeef", "X-GitHub-Event": "pull_request"},
        )
        assert status == 401
        status, _ = _post_raw(port, "/webhook", body, {"X-GitHub-Event": "pull_request"})
        assert status == 401

        # Duplicate signature header -> 400
        dup_sig_raw = (
            f"POST /webhook HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"X-Hub-Signature-256: {hmac_sig}\r\n"
            f"X-Hub-Signature-256: {hmac_sig}\r\n"
            f"X-GitHub-Event: pull_request\r\n\r\n"
        ).encode() + body
        assert b"400 Bad Request" in _raw_http_exchange(port, dup_sig_raw)

        # Missing Content-Length -> 411
        no_cl = b"POST /webhook HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
        assert b"411 Length Required" in _raw_http_exchange(port, no_cl)

        # Duplicate Content-Length -> 400
        dup_cl = (
            b"POST /webhook HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}"
        )
        assert b"400 Bad Request" in _raw_http_exchange(port, dup_cl)

        # Transfer-Encoding: chunked -> 400
        chunked = (
            b"POST /webhook HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n"
        )
        assert b"400 Bad Request" in _raw_http_exchange(port, chunked)

        # Oversized Content-Length (> max_body_bytes=1024) -> 413 BEFORE buffering
        oversized = b"POST /webhook HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 999999\r\n\r\n"
        assert b"413" in _raw_http_exchange(port, oversized)
        huge_header = oversized.replace(b"999999", b"9" * 5000)
        assert b"413" in _raw_http_exchange(port, huge_header)
    finally:
        gh_srv.stop(timeout_sec=5.0)

    # 2. GitLab exact constant-time token verification
    gl_wakes = [0]
    gl_srv = WebhookWakeupServer(
        WebhookTriggerConfig(
            enabled=True, provider="gitlab", secret_env="S", bind_port=0, debounce_sec=0.0
        ),
        secret=secret,
        on_wakeup=lambda: gl_wakes.__setitem__(0, gl_wakes[0] + 1),
    )
    gl_srv.start()
    try:
        st, _ = _post_raw(
            gl_srv.bound_port,
            "/webhook",
            body,
            {"X-Gitlab-Token": secret, "X-Gitlab-Event": "Merge Request Hook"},
        )
        assert st == 202 and gl_wakes[0] == 1
        st, _ = _post_raw(
            gl_srv.bound_port,
            "/webhook",
            body,
            {"X-Gitlab-Token": "wrong", "X-Gitlab-Event": "Merge Request Hook"},
        )
        assert st == 401 and gl_wakes[0] == 1
        st, _ = _post_raw(
            gl_srv.bound_port,
            "/webhook",
            body,
            {"X-Gitlab-Token": secret, "X-Gitlab-Event": "Issue Hook"},
        )
        assert st == 204 and gl_wakes[0] == 1
    finally:
        gl_srv.stop(timeout_sec=5.0)

    # 3. Bitbucket Server & Cloud: X-Hub-Signature AND optional X-Hub-Signature-256 compat
    for provider, wake_ev, ping_ev in (
        ("bitbucket_server", "pr:reviewer:approved", "diagnostics:ping"),
        ("bitbucket_cloud", "pullrequest:approved", "repo:fork"),
    ):
        bb_wakes = [0]
        bb_srv = WebhookWakeupServer(
            WebhookTriggerConfig(
                enabled=True,
                provider=provider,  # type: ignore[arg-type]
                secret_env="S",
                bind_port=0,
                debounce_sec=0.0,
            ),
            secret=secret,
            on_wakeup=lambda b=bb_wakes: b.__setitem__(0, b[0] + 1),  # type: ignore[misc]
        )
        bb_srv.start()
        try:
            st1, _ = _post_raw(
                bb_srv.bound_port,
                "/webhook",
                body,
                {"X-Hub-Signature": hmac_sig, "X-Event-Key": wake_ev},
            )
            st2, _ = _post_raw(
                bb_srv.bound_port,
                "/webhook",
                body,
                {"X-Hub-Signature-256": hmac_sig, "X-Event-Key": wake_ev},
            )
            st3, _ = _post_raw(
                bb_srv.bound_port,
                "/webhook",
                body,
                {"X-Hub-Signature": hmac_sig, "X-Event-Key": ping_ev},
            )
            # Both signature headers together rejected as duplicate -> 400
            st4, _ = _post_raw(
                bb_srv.bound_port,
                "/webhook",
                body,
                {
                    "X-Hub-Signature": hmac_sig,
                    "X-Hub-Signature-256": hmac_sig,
                    "X-Event-Key": wake_ev,
                },
            )
            assert st1 == 202 and st2 == 202 and st3 == 204 and st4 == 400
            assert bb_wakes[0] == 2
        finally:
            bb_srv.stop(timeout_sec=5.0)

    # 4. Debounce coalescing: 5 rapid webhooks coalesce into 1 wakeup
    debounced_wakes = [0]
    debounced_evt = threading.Event()

    def _debounced_cb() -> None:
        debounced_wakes[0] += 1
        debounced_evt.set()

    db_srv = WebhookWakeupServer(
        WebhookTriggerConfig(
            enabled=True,
            provider="github",
            secret_env="S",
            bind_port=0,
            debounce_sec=0.15,
        ),
        secret=secret,
        on_wakeup=_debounced_cb,
    )
    db_srv.start()
    try:
        for _ in range(5):
            st, _ = _post_raw(
                db_srv.bound_port,
                "/webhook",
                body,
                {"X-Hub-Signature-256": hmac_sig, "X-GitHub-Event": "push"},
            )
            assert st == 202
        assert debounced_evt.wait(timeout=2.0)
        time.sleep(0.1)
        assert debounced_wakes[0] == 1
    finally:
        db_srv.stop(timeout_sec=5.0)


def test_webhook_server_concurrency_cap_503_and_slow_request_timeout() -> None:
    """Excess concurrent connections get 503; stalled partial requests hit socket_timeout_sec."""
    srv = WebhookWakeupServer(
        WebhookTriggerConfig(
            enabled=True,
            provider="gitlab",
            secret_env="S",
            bind_port=0,
            max_concurrent_requests=1,
            socket_timeout_sec=0.35,
            debounce_sec=0.0,
        ),
        secret="tok",
    )
    srv.start()
    try:
        port = srv.bound_port
        # Hold the single concurrency slot open with a slow partial body
        slow_sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        try:
            slow_sock.sendall(
                b"POST /webhook HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Length: 50\r\n"
                b"X-Gitlab-Token: tok\r\n"
                b"X-Gitlab-Event: Push Hook\r\n\r\n"
                b"part"
            )
            time.sleep(0.05)

            # Second concurrent connection MUST be rejected with 503 immediately
            resp_503 = _raw_http_exchange(
                port,
                b"POST /webhook HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 2\r\n\r\n{}",
                timeout=2.0,
            )
            assert b"503 Service Unavailable" in resp_503

            # First connection times out under socket_timeout_sec and returns 408
            slow_sock.settimeout(2.0)
            slow_resp = slow_sock.recv(4096)
            assert b"408" in slow_resp
        finally:
            slow_sock.close()
    finally:
        srv.stop(timeout_sec=5.0)


def test_webhook_thread_start_failure_closes_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    server = WebhookWakeupServer(
        WebhookTriggerConfig(enabled=True, provider="github", secret_env="S", bind_port=0),
        secret="test-secret",
    )
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", Mock(side_effect=RuntimeError("start failed")))
        shutdown = Mock()
        patch.setattr("forgecruise.webhook._BoundedWebhookHTTPServer.shutdown", shutdown)
        with pytest.raises(RuntimeError, match="start failed"):
            server.start()
        assert not server.is_running
        server.stop()
        shutdown.assert_not_called()
    server.start()
    try:
        assert server.is_running
    finally:
        server.stop()


def test_scheduler_webhook_and_notifier_lifecycle_across_drain_stop_max_cycles_and_startup_error(
    temp_repo: Path,
    tmp_path: Path,
) -> None:
    """Verify webhook starts after _WakeupPipe and stops cleanly across all exit modes."""
    secret = "lifecycle-secret"

    # 1. max_cycles exit + real webhook wakeup cutting sleep short
    engine, _ss, store = _build_local_engine(temp_repo)
    try:
        order: list[str] = []

        class _TrackedWebhook(WebhookWakeupServer):
            def start(self) -> None:
                order.append("webhook.start")
                super().start()

            def stop(self, timeout_sec: float = 5.0) -> None:
                order.append("webhook.stop")
                super().stop(timeout_sec=timeout_sec)

        class _TrackedNotifier(_ListNotifier):
            def close(self, timeout_sec: float = 5.0) -> None:
                order.append("notifier.close")
                super().close(timeout_sec=timeout_sec)

        wh = _TrackedWebhook(
            WebhookTriggerConfig(
                enabled=True,
                provider="gitlab",
                secret_env="S",
                bind_port=0,
                debounce_sec=0.0,
            ),
            secret=secret,
        )
        notif = _TrackedNotifier()
        fetched = threading.Event()
        fetch = Mock(side_effect=fetched.set)
        sched = ConcurrentScheduler(
            engine,
            interval=10.0,
            fetch_fn=fetch,
            notifier=notif,
            webhook_server=wh,
        )

        # Wake cycle 1 early via real HTTP webhook so max_cycles=2 completes fast (<2s)
        def _send_wake() -> None:
            deadline = time.monotonic() + 3.0
            while not wh.is_running and time.monotonic() < deadline:
                time.sleep(0.02)
            assert fetched.wait(3.0)
            st, _ = _post_raw(
                wh.bound_port,
                "/webhook",
                b"{}",
                {"X-Gitlab-Token": secret, "X-Gitlab-Event": "Push Hook"},
            )
            assert st == 202

        sender = threading.Thread(target=_send_wake, daemon=True)
        sender.start()
        t0 = time.monotonic()
        summary = sched.run_forever(max_cycles=2)
        elapsed = time.monotonic() - t0
        sender.join(timeout=3.0)

        assert summary.cycles == 2
        assert fetch.call_count == 2
        sched._maybe_fetch()
        assert fetch.call_count == 2
        assert elapsed < 3.0
        assert not wh.is_running
        assert notif.closed is True
        assert order == ["webhook.start", "webhook.stop", "notifier.close"]

        # 2. Drain (SIGUSR1) stops webhook first and polls committed events through final reap
        wh_drain = _TrackedWebhook(
            WebhookTriggerConfig(
                enabled=True,
                provider="gitlab",
                secret_env="S",
                bind_port=0,
                debounce_sec=0.0,
            ),
            secret=secret,
        )
        notif_drain = _TrackedNotifier()
        sched_drain = ConcurrentScheduler(
            engine,
            interval=5.0,
            notifier=notif_drain,
            webhook_server=wh_drain,
        )

        def _trigger_drain() -> None:
            deadline = time.monotonic() + 3.0
            while not wh_drain.is_running and time.monotonic() < deadline:
                time.sleep(0.02)
            store.append_event("run.merged", "Merged during drain", spec_id="FIX-050", run_id="r50")
            sched_drain.request_drain()

        threading.Thread(target=_trigger_drain, daemon=True).start()
        drain_summary = sched_drain.run_forever()
        assert drain_summary.drained is True
        assert not wh_drain.is_running
        assert any(ev.spec_id == "FIX-050" for ev in notif_drain.events)

        # 3. Stop (SIGTERM/SIGINT) cleans up webhook and notifier cleanly
        wh_stop = _TrackedWebhook(
            WebhookTriggerConfig(
                enabled=True,
                provider="gitlab",
                secret_env="S",
                bind_port=0,
                debounce_sec=0.0,
            ),
            secret=secret,
        )
        notif_stop = _TrackedNotifier()
        sched_stop = ConcurrentScheduler(
            engine,
            interval=5.0,
            notifier=notif_stop,
            webhook_server=wh_stop,
        )

        def _trigger_stop() -> None:
            deadline = time.monotonic() + 3.0
            while not wh_stop.is_running and time.monotonic() < deadline:
                time.sleep(0.02)
            sched_stop.request_stop()

        threading.Thread(target=_trigger_stop, daemon=True).start()
        sched_stop.run_forever()
        assert not wh_stop.is_running
        assert notif_stop.closed is True

        # 4. Startup failure (symlink state_path) closes notifier without starting webhook
        bad_link = tmp_path / "symlink_state.json"
        bad_link.symlink_to(tmp_path / "nowhere.json")
        order.clear()
        wh_fail = _TrackedWebhook(
            WebhookTriggerConfig(
                enabled=True,
                provider="gitlab",
                secret_env="S",
                bind_port=0,
            ),
            secret=secret,
        )
        notif_fail = _TrackedNotifier()
        sched_fail = ConcurrentScheduler(
            engine,
            interval=5.0,
            notifier=notif_fail,
            webhook_server=wh_fail,
            state_path=bad_link,
            state_dir=tmp_path,
        )
        with pytest.raises(ValueError):
            sched_fail.run_forever(max_cycles=1)
        assert "webhook.start" not in order
        assert notif_fail.closed is True
    finally:
        store.close()


def test_build_event_notifier_returns_none_when_disabled_or_empty(tmp_path: Path) -> None:
    assert build_event_notifier(None, cwd=tmp_path) is None
    assert build_event_notifier(NotificationConfig(enabled=False, sinks=[]), cwd=tmp_path) is None
    assert build_event_notifier(NotificationConfig(enabled=True, sinks=[]), cwd=tmp_path) is None


def test_webhook_non_ascii_signature_returns_401_and_slowloris_drip_hits_cumulative_deadline() -> (
    None
):
    """Non-ASCII signature headers return 401; slowloris byte-dripping hits cumulative deadline."""
    body = b'{"ok":true}'

    # 1. Non-ASCII signature bytes return 401 cleanly (never TypeError / empty drop)
    for provider, sig_header, ev_header, ev_value in (
        ("github", b"X-Hub-Signature-256", b"X-GitHub-Event", b"pull_request"),
        ("bitbucket_server", b"X-Hub-Signature", b"X-Event-Key", b"pr:opened"),
        ("bitbucket_cloud", b"X-Hub-Signature", b"X-Event-Key", b"pullrequest:updated"),
    ):
        srv = WebhookWakeupServer(
            WebhookTriggerConfig(
                enabled=True,
                provider=provider,  # type: ignore[arg-type]
                secret_env="S",
                bind_port=0,
                debounce_sec=0.0,
            ),
            secret="my-secret",
        )
        srv.start()
        try:
            raw_req = (
                b"POST /webhook HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                + f"Content-Length: {len(body)}\r\n".encode("ascii")
                + sig_header
                + b": sha256=\xff\xfe\r\n"
                + ev_header
                + b": "
                + ev_value
                + b"\r\n\r\n"
                + body
            )
            resp = _raw_http_exchange(srv.bound_port, raw_req, timeout=2.0)
            assert b"401 Unauthorized" in resp
        finally:
            srv.stop(timeout_sec=5.0)

    # 2. Slowloris byte-dripping in BOTH body and headers hits single cumulative deadline
    drip_wakes = [0]
    drip_srv = WebhookWakeupServer(
        WebhookTriggerConfig(
            enabled=True,
            provider="gitlab",
            secret_env="S",
            bind_port=0,
            socket_timeout_sec=0.35,
            debounce_sec=0.0,
        ),
        secret="tok",
        on_wakeup=lambda: drip_wakes.__setitem__(0, drip_wakes[0] + 1),
    )
    drip_srv.start()
    try:
        port = drip_srv.bound_port

        # 2a. Body byte-dripping (1 byte every 0.12s over 10 bytes = 1.2s > 0.35s deadline)
        t0 = time.monotonic()
        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
            sock.settimeout(2.0)
            sock.sendall(
                b"POST /webhook HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Length: 10\r\n"
                b"X-Gitlab-Token: tok\r\n"
                b"X-Gitlab-Event: Push Hook\r\n\r\n"
            )
            for _ in range(10):
                try:
                    sock.sendall(b"a")
                except OSError:
                    break
                time.sleep(0.12)
            resp_body_drip = sock.recv(4096)
        elapsed_body = time.monotonic() - t0
        assert b"408" in resp_body_drip
        assert elapsed_body < 1.0
        assert drip_wakes[0] == 0

        # 2b. Header line-dripping (1 header every 0.12s over 6 lines = 0.72s > 0.35s deadline)
        t1 = time.monotonic()
        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
            sock.settimeout(2.0)
            sock.sendall(b"POST /webhook HTTP/1.1\r\n")
            lines = [
                b"Host: 127.0.0.1\r\n",
                b"X-Gitlab-Token: tok\r\n",
                b"X-Gitlab-Event: Push Hook\r\n",
                b"X-Pad-1: a\r\n",
                b"X-Pad-2: b\r\n",
                b"Content-Length: 2\r\n\r\n{}",
            ]
            for line in lines:
                time.sleep(0.12)
                try:
                    sock.sendall(line)
                except OSError:
                    break
            resp_hdr_drip = sock.recv(4096)
        elapsed_hdr = time.monotonic() - t1
        assert b"202" not in resp_hdr_drip
        assert elapsed_hdr < 1.0
        assert drip_wakes[0] == 0
    finally:
        drip_srv.stop(timeout_sec=5.0)


# ----------------------------------------------------------------------
# 5. FEAT-081: WebhookWakeupHint extraction, safety, coalescing & spec_owner
# ----------------------------------------------------------------------


def test_webhook_hint_extraction_all_providers_file_rejection_creds_ports_and_scm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify hint extraction across all 4 providers, file:// pre-check, creds, ports, /scm/."""
    # 1. GitHub: clone_url (with credentials + query), ssh_url, full_name
    gh_payload = json.dumps(
        {
            "repository": {
                "clone_url": "https://x-access-token:ghs_secret@GitHub.com:443/Org/Repo.git?ref=1",
                "ssh_url": "git@github.com:Org/Repo.git",
                "full_name": "Org/Repo",
            }
        }
    ).encode("utf-8")
    gh_hint = extract_webhook_wakeup_hint("github", "pull_request", gh_payload)
    assert gh_hint == WebhookWakeupHint(
        provider="github",
        event_name="pull_request",
        repo_urls=("github.com/org/repo",),
        repo_slugs=("org/repo",),
    )
    assert "ghs_secret" not in str(gh_hint)

    # 2. GitLab: project.git_http_url, git_ssh_url (custom port), path_with_namespace
    gl_payload = json.dumps(
        {
            "project": {
                "git_http_url": "https://oauth2:tok@gitlab.internal:8443/Group/Sub/Service.git",
                "git_ssh_url": "ssh://git@gitlab.internal:2222/Group/Sub/Service.git",
                "path_with_namespace": "Group/Sub/Service",
            }
        }
    ).encode("utf-8")
    gl_hint = extract_webhook_wakeup_hint("gitlab", "Merge Request Hook", gl_payload)
    assert gl_hint is not None
    assert gl_hint.provider == "gitlab"
    assert gl_hint.event_name == "merge request hook"
    assert gl_hint.repo_urls == (
        "gitlab.internal:8443/group/sub/service",
        "gitlab.internal:2222/group/sub/service",
    )
    assert gl_hint.repo_slugs == ("group/sub/service",)
    assert (
        canonical_repo_url_key(gl_hint.repo_urls[0])
        == canonical_repo_url_key(gl_hint.repo_urls[1])
        == "gitlab.internal/group/sub/service"
    )

    # 3. Bitbucket Server: pr:* uses pullRequest.toRef.repository (ignores fromRef fork!)
    bbs_pr_payload = json.dumps(
        {
            "pullRequest": {
                "fromRef": {
                    "repository": {
                        "slug": "fork-payments",
                        "project": {"key": "FORK"},
                        "links": {
                            "clone": [
                                {
                                    "href": "https://bb.corp/scm/FORK/fork-payments.git",
                                    "name": "http",
                                }
                            ]
                        },
                    }
                },
                "toRef": {
                    "repository": {
                        "slug": "payments",
                        "project": {"key": "ENG"},
                        "links": {
                            "clone": [
                                {
                                    "href": "https://user:pass@bb.corp:8443/bitbucket/scm/ENG/payments.git",
                                    "name": "http",
                                },
                                {
                                    "href": "ssh://git@bb.corp:7999/eng/payments.git",
                                    "name": "ssh",
                                },
                            ]
                        },
                    }
                },
            }
        }
    ).encode("utf-8")
    bbs_pr_hint = extract_webhook_wakeup_hint("bitbucket_server", "pr:approved", bbs_pr_payload)
    assert bbs_pr_hint is not None
    assert bbs_pr_hint.repo_slugs == ("eng/payments",)
    assert bbs_pr_hint.repo_urls == (
        "bb.corp:8443/bitbucket/scm/eng/payments",
        "bb.corp:7999/eng/payments",
    )
    assert (
        canonical_repo_url_key(bbs_pr_hint.repo_urls[0])
        == canonical_repo_url_key(bbs_pr_hint.repo_urls[1])
        == "bb.corp/eng/payments"
    )

    # 4. Bitbucket Server: repo:* uses top-level repository
    bbs_repo_payload = json.dumps(
        {
            "repository": {
                "slug": "core",
                "project": {"key": "PLAT"},
                "links": {
                    "clone": [
                        {"href": "https://bb.corp/scm/PLAT/core.git", "name": "http"},
                    ]
                },
            }
        }
    ).encode("utf-8")
    bbs_repo_hint = extract_webhook_wakeup_hint(
        "bitbucket_server", "repo:refs_changed", bbs_repo_payload
    )
    assert bbs_repo_hint == WebhookWakeupHint(
        provider="bitbucket_server",
        event_name="repo:refs_changed",
        repo_urls=("bb.corp/scm/plat/core",),
        repo_slugs=("plat/core",),
    )

    # 5. Bitbucket Cloud: pullrequest.destination.repository (pr) and top-level repository (repo)
    bbc_pr_payload = json.dumps(
        {
            "pullrequest": {
                "destination": {
                    "repository": {
                        "full_name": "TeamWS/Billing",
                        "links": {"html": {"href": "https://bitbucket.org/TeamWS/Billing"}},
                    }
                }
            }
        }
    ).encode("utf-8")
    bbc_pr_hint = extract_webhook_wakeup_hint(
        "bitbucket_cloud", "pullrequest:approved", bbc_pr_payload
    )
    assert bbc_pr_hint == WebhookWakeupHint(
        provider="bitbucket_cloud",
        event_name="pullrequest:approved",
        repo_urls=("bitbucket.org/teamws/billing",),
        repo_slugs=("teamws/billing",),
    )

    bbc_repo_payload = json.dumps(
        {
            "repository": {
                "full_name": "TeamWS/Core",
                "links": {"html": {"href": "https://bitbucket.org/TeamWS/Core"}},
            }
        }
    ).encode("utf-8")
    bbc_repo_hint = extract_webhook_wakeup_hint("bitbucket_cloud", "repo:push", bbc_repo_payload)
    assert bbc_repo_hint == WebhookWakeupHint(
        provider="bitbucket_cloud",
        event_name="repo:push",
        repo_urls=("bitbucket.org/teamws/core",),
        repo_slugs=("teamws/core",),
    )

    # 6. Malformed JSON and non-object JSON return None (wildcard collapse)
    assert extract_webhook_wakeup_hint("github", "push", b"{not-json") is None
    assert extract_webhook_wakeup_hint("github", "push", b"[1, 2, 3]") is None
    assert extract_webhook_wakeup_hint("github", "push", b"{}") is None

    # 7. Reject file:// and local filesystem paths BEFORE calling normalize_git_url
    forbidden_normalize = Mock(side_effect=AssertionError("normalize_git_url must not be called"))
    monkeypatch.setattr("forgecruise.webhook.normalize_git_url", forbidden_normalize)
    for bad_url in (
        "file:///tmp/repo.git",
        "FILE://localhost/etc/passwd",
        "/tmp/local/repo.git",
        "./relative/repo",
        "../parent/repo",
        "~/user-repo",
        "C:/Windows/repo",
        "C:\\Windows\\repo",
        "ftp://example.com/org/repo.git",
        "https://github.com/org/../../etc/passwd",
    ):
        assert normalize_webhook_repo_url(bad_url) is None
    forbidden_normalize.assert_not_called()

    # Payload with ONLY file:// URL and no slug returns None without calling normalize_git_url
    file_only_payload = json.dumps({"repository": {"clone_url": "file:///tmp/repo.git"}}).encode(
        "utf-8"
    )
    assert extract_webhook_wakeup_hint("github", "push", file_only_payload) is None
    forbidden_normalize.assert_not_called()


def test_webhook_server_hint_coalescing_malformed_json_overflow_and_pr_comment_ignored() -> None:
    """Verify debounce coalescing, cap-64 overflow, malformed 202 wildcard & pr:comment 204."""
    secret = "hint-secret-456"

    def _sign(body: bytes) -> str:
        return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    # 1. Bitbucket Server pr:comment:added stays strictly out of webhook.py (204, no wakeup)
    bb_batches: list[frozenset[WebhookWakeupHint] | None] = []
    bb_srv = WebhookWakeupServer(
        WebhookTriggerConfig(
            enabled=True,
            provider="bitbucket_server",
            secret_env="S",
            bind_port=0,
            debounce_sec=0.0,
        ),
        secret=secret,
        on_wakeup_hints=bb_batches.append,
    )
    bb_srv.start()
    try:
        body = b'{"pullRequest":{"toRef":{"repository":{"slug":"app","project":{"key":"ENG"}}}}}'
        st, _ = _post_raw(
            bb_srv.bound_port,
            "/webhook",
            body,
            {"X-Hub-Signature": _sign(body), "X-Event-Key": "pr:comment:added"},
        )
        assert st == 204
        assert bb_batches == []
    finally:
        bb_srv.stop(timeout_sec=5.0)

    # 2. Debounce coalesces distinct hints, collapses malformed JSON & cap-64 overflow to None
    received: list[frozenset[WebhookWakeupHint] | None] = []
    batch_ready = threading.Event()

    def _on_hints(batch: frozenset[WebhookWakeupHint] | None) -> None:
        received.append(batch)
        batch_ready.set()

    gh_srv = WebhookWakeupServer(
        WebhookTriggerConfig(
            enabled=True,
            provider="github",
            secret_env="S",
            bind_port=0,
            debounce_sec=0.12,
        ),
        secret=secret,
        on_wakeup_hints=_on_hints,
    )
    gh_srv.start()
    try:
        port = gh_srv.bound_port

        # 2a. Two distinct valid repos coalesce into a 2-element frozenset
        for repo in ("org/alpha", "org/beta", "org/alpha"):
            b = json.dumps({"repository": {"full_name": repo}}).encode("utf-8")
            st, _ = _post_raw(
                port,
                "/webhook",
                b,
                {"X-Hub-Signature-256": _sign(b), "X-GitHub-Event": "push"},
            )
            assert st == 202
        assert batch_ready.wait(timeout=2.0)
        assert len(received) == 1
        assert received[0] is not None
        assert {h.repo_slugs for h in received[0]} == {("org/alpha",), ("org/beta",)}

        # 2b. Verified wakeable event with malformed JSON -> HTTP 202 and collapses batch to None
        received.clear()
        batch_ready.clear()
        valid_b = json.dumps({"repository": {"full_name": "org/alpha"}}).encode("utf-8")
        bad_b = b"{not-valid-json"
        st1, _ = _post_raw(
            port,
            "/webhook",
            valid_b,
            {"X-Hub-Signature-256": _sign(valid_b), "X-GitHub-Event": "push"},
        )
        st2, _ = _post_raw(
            port,
            "/webhook",
            bad_b,
            {"X-Hub-Signature-256": _sign(bad_b), "X-GitHub-Event": "push"},
        )
        assert st1 == 202 and st2 == 202
        assert batch_ready.wait(timeout=2.0)
        assert received == [None]

        # 2c. Overflow (> MAX_WAKEUP_HINTS=64 distinct hints in one window) collapses to None
        received.clear()
        batch_ready.clear()
        for idx in range(MAX_WAKEUP_HINTS + 1):
            hint = WebhookWakeupHint(
                provider="github",
                event_name="push",
                repo_slugs=(f"org/repo-{idx}",),
            )
            gh_srv._schedule_wakeup(hint)
        assert batch_ready.wait(timeout=2.0)
        assert received == [None]
    finally:
        gh_srv.stop(timeout_sec=5.0)


def test_notification_event_spec_owner_serialization_redaction_and_per_event_isolation(
    temp_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify spec_owner in NotificationEvent, Webhook/Command sinks, and DB lookup isolation."""
    # 1. Default None for backward compatibility, explicit spec_owner serialized in to_dict()
    ev_default = _sample_event()
    assert ev_default.spec_owner is None
    assert "spec_owner" in ev_default.to_dict()
    assert ev_default.to_dict()["spec_owner"] is None

    ev_owned = NotificationEvent(
        event_type="run.needs_human",
        project_id="demo",
        spec_id="FIX-001",
        run_id="run-001",
        gate="awaiting_pr_approval",
        severity="warning",
        summary="Ready for review",
        pr_url="https://github.com/org/repo/pull/1",
        timestamp="2026-12-30T00:00:00Z",
        dedupe_key="k1",
        spec_owner="alice\r\n",
    )

    # 2. CompositeEventNotifier preserves sanitized spec_owner and redacts secrets in it
    delivered: list[NotificationEvent] = []

    class _MemSink:
        name = "mem"

        def deliver(self, event: NotificationEvent) -> None:
            delivered.append(event)

    comp = CompositeEventNotifier(
        [SinkRegistration(sink=_MemSink(), dedupe_window_sec=0)],
        secret_values=("SECRET_OWNER_TOK",),
    )
    comp.notify(ev_owned)
    comp.notify(
        NotificationEvent(
            event_type="run.merged",
            project_id="demo",
            spec_id="FIX-002",
            run_id="run-002",
            gate=None,
            severity="info",
            summary="Merged",
            pr_url=None,
            timestamp="2026-12-30T00:00:01Z",
            dedupe_key="k2",
            spec_owner="bob-SECRET_OWNER_TOK",
        )
    )
    comp.close(timeout_sec=5.0)
    assert [e.spec_owner for e in delivered] == ["alice", "bob-[REDACTED]"]

    # 3. WebhookSink POST JSON & CommandSink stdin JSON both include "spec_owner"
    captured_http: list[dict[str, Any]] = []

    class _HookHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            captured_http.append(json.loads(self.rfile.read(length).decode("utf-8")))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _HookHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        wh_sink = WebhookSink(WebhookSinkConfig(url=f"http://127.0.0.1:{port}/notify"), env={})
        wh_sink.deliver(delivered[0])
        assert len(captured_http) == 1
        assert captured_http[0]["spec_owner"] == "alice"
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5.0)

    out_file = tmp_path / "cmd_owner.json"
    script = tmp_path / "capture_owner.py"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "payload = json.loads(sys.stdin.read())\n"
        f"open({str(out_file)!r}, 'w', encoding='utf-8').write(json.dumps(payload))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    cmd_sink = CommandSink(CommandSinkConfig(argv=[str(script)], timeout_sec=5.0), cwd=tmp_path)
    cmd_sink.deliver(delivered[0])
    cmd_payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert cmd_payload["spec_owner"] == "alice"

    # 3b. OrcaBotSink routing stays unchanged when spec_owner is populated
    orca_calls: list[list[str]] = []

    def _orca_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        orca_calls.append(list(argv))
        if argv[1:4] == ["bot", "item", "add"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"ok": True, "result": {"id": 99}}), stderr=""
            )
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"ok": True}), stderr="")

    orca_sink = OrcaBotSink(
        OrcaBotSinkConfig(bot_name="forge-bot"),
        client=OrcaCLIClient(cli_bin="/usr/local/bin/orca-fake", runner_fn=_orca_runner),
    )
    orca_sink.deliver(delivered[0])
    assert len(orca_calls) == 2
    assert orca_calls[0][:4] == ["/usr/local/bin/orca-fake", "bot", "item", "add"]
    assert orca_calls[1][:5] == ["/usr/local/bin/orca-fake", "bot", "item", "set", "99"]

    # 4. _poll_committed_events resolves spec_owner via get_indexed_spec with per-event isolation
    engine, spec_store, store = _build_local_engine(temp_repo)
    try:
        s_alice = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="owned-alice",
            title="Owned by alice",
            owner="alice",
        )
        s_bob = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="owned-bob",
            title="Owned by bob",
            owner="bob",
        )
        store.sync_specs(spec_store.list_specs(include_archived=True))

        notifier = _ListNotifier()
        sched = ConcurrentScheduler(engine, notifier=notifier)
        sched._init_event_cursor(sched._projects[0])

        orig_get_indexed = store.get_indexed_spec

        def _flaky_get_indexed(spec_id: str) -> Any:
            if spec_id == "FIX-999":
                raise RuntimeError("transient sqlite read error")
            return orig_get_indexed(spec_id)

        monkeypatch.setattr(store, "get_indexed_spec", _flaky_get_indexed)

        store.append_event("run.needs_human", "alice paused", spec_id=s_alice.id, run_id="r1")
        store.append_event("run.aborted", "boom lookup", spec_id="FIX-999", run_id="r2")
        store.append_event("run.merged", "unindexed spec", spec_id="FIX-888", run_id="r3")
        store.append_event("run.merged", "bob merged", spec_id=s_bob.id, run_id="r4")

        sched._poll_committed_events()
        assert [(e.spec_id, e.spec_owner) for e in notifier.events] == [
            (s_alice.id, "alice"),
            ("FIX-999", None),
            ("FIX-888", None),
            (s_bob.id, "bob"),
        ]
    finally:
        store.close()


def test_research_decision_required_gate_maps_to_warning_severity() -> None:
    from forgecruise.models import RuntimeEvent
    from forgecruise.notifications import map_runtime_event_to_notification

    ev = RuntimeEvent(
        id=99,
        event_type="run.needs_human",
        spec_id="SPIKE-042",
        run_id="run-042",
        message="Research verdict ready for synthesis decision.",
        payload={"gate": "research_decision_required"},
    )
    notif = map_runtime_event_to_notification("proj-a", ev)
    assert notif is not None
    assert notif.gate == "research_decision_required"
    assert notif.severity == "warning"


def test_les_012_spec_owner_redacted_before_truncation_end_to_end(tmp_path: Path) -> None:
    """LES-012: mapper defers spec_owner truncation/normalization until destination redaction."""
    from forgecruise.models import RuntimeEvent
    from forgecruise.notifications import MAX_SPEC_OWNER_CHARS, map_runtime_event_to_notification

    secret_single = "CFG_OWNER_SECRET_MARKER_987654321"
    secret_multiline = "CFG_MULTI_SECRET_LINE1\nCFG_MULTI_SECRET_LINE2"
    pem_begin = "-----BEGIN " + "PRIVATE KEY-----"
    pem_end = "-----END " + "PRIVATE KEY-----"
    pem_body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC"
    pem_secret = f"{pem_begin}\n{pem_body}\n{pem_end}"

    # 1. Synthetic 109-char prefix + configured secret marker straddling the 128-char cut.
    prefix_109 = "o" * 109
    raw_owner_cut = f"{prefix_109}{secret_single}"
    assert len(raw_owner_cut) > MAX_SPEC_OWNER_CHARS

    # 2. Synthetic multiline configured secret marker (would break if normalized before redaction).
    raw_owner_multiline = f"benign-owner-team\n{secret_multiline}"

    # 3. Synthetic 109-char prefix + multiline PEM secret straddling the 128-char cut.
    raw_owner_pem = f"{prefix_109}\n{pem_secret}"

    ev_cut = map_runtime_event_to_notification(
        "proj-a",
        RuntimeEvent(
            id=1,
            event_type="run.needs_human",
            spec_id="FIX-043",
            run_id="run-cut",
            message="Benign summary for cut test.",
            payload={"gate": "circuit_breaker_tripped"},
        ),
        spec_owner=raw_owner_cut,
    )
    ev_multi = map_runtime_event_to_notification(
        "proj-a",
        RuntimeEvent(
            id=2,
            event_type="run.merged",
            spec_id="FIX-043",
            run_id="run-multi",
            message="Benign summary for multiline test.",
        ),
        spec_owner=raw_owner_multiline,
    )
    ev_pem = map_runtime_event_to_notification(
        "proj-a",
        RuntimeEvent(
            id=3,
            event_type="run.aborted",
            spec_id="FIX-043",
            run_id="run-pem",
            message="Benign summary for PEM test.",
        ),
        spec_owner=raw_owner_pem,
    )
    assert ev_cut is not None and ev_multi is not None and ev_pem is not None
    # Mapper preserves raw spec_owner intact so destination redaction sees complete sentinels.
    assert ev_cut.spec_owner == raw_owner_cut
    assert ev_multi.spec_owner == raw_owner_multiline
    assert ev_pem.spec_owner == raw_owner_pem

    # Deliver end-to-end through CompositeEventNotifier -> RecordingSink, WebhookSink, CommandSink.
    delivered_mem: list[NotificationEvent] = []
    delivered_http: list[dict[str, Any]] = []

    class _MemSink:
        name = "mem"

        def deliver(self, event: NotificationEvent) -> None:
            delivered_mem.append(event)

    class _HookHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            delivered_http.append(json.loads(self.rfile.read(length).decode("utf-8")))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    cmd_log = tmp_path / "cmd_delivered.jsonl"
    cmd_script = tmp_path / "capture_jsonl.py"
    cmd_script.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"with open({str(cmd_log)!r}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(sys.stdin.read())\n",
        encoding="utf-8",
    )
    cmd_script.chmod(0o755)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _HookHandler)
    port = srv.server_address[1]
    srv_thread = threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    srv_thread.start()
    try:
        wh_sink = WebhookSink(WebhookSinkConfig(url=f"http://127.0.0.1:{port}/hook"), env={})
        cmd_sink = CommandSink(
            CommandSinkConfig(argv=[str(cmd_script)], timeout_sec=5.0),
            cwd=tmp_path,
        )
        notifier = CompositeEventNotifier(
            [
                SinkRegistration(sink=_MemSink(), dedupe_window_sec=0),
                SinkRegistration(sink=wh_sink, dedupe_window_sec=0),
                SinkRegistration(sink=cmd_sink, dedupe_window_sec=0),
            ],
            secret_values=(secret_single, secret_multiline),
        )
        notifier.notify(ev_cut)
        notifier.notify(ev_multi)
        notifier.notify(ev_pem)
        notifier.close(timeout_sec=5.0)
    finally:
        srv.shutdown()
        srv.server_close()
        srv_thread.join(timeout=5.0)

    cmd_events = [
        json.loads(line)
        for line in cmd_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(delivered_mem) == 3
    assert len(delivered_http) == 3
    assert len(cmd_events) == 3

    leaked_fragments = (
        secret_single,
        "CFG_OWNER_SECRET",
        "MARKER_987654321",
        "CFG_MULTI_SECRET",
        "LINE1",
        "LINE2",
        "BEGIN PRIVATE KEY",
        "END PRIVATE KEY",
        pem_body[:16],
        pem_body[-16:],
    )

    for sink_payloads in (
        [e.to_dict() for e in delivered_mem],
        delivered_http,
        cmd_events,
    ):
        owners = [item["spec_owner"] for item in sink_payloads]
        for owner in owners:
            assert isinstance(owner, str)
            assert len(owner) <= MAX_SPEC_OWNER_CHARS
            assert "[REDACTED]" in owner
            for frag in leaked_fragments:
                assert frag not in owner
        # Preserved benign text across all three cases
        assert owners[0] == f"{prefix_109}[REDACTED]"
        assert owners[1] == "benign-owner-team [REDACTED]"
        assert owners[2] == f"{prefix_109} [REDACTED]"
