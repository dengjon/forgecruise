"""Local Linux Docker backend with per-invocation isolation and watchdogs."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

import httpx

from forgecruise.errors import BudgetExhaustedError, InfraError
from forgecruise.models import Run

from .antigravity import configure

ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "HOME": "/nonexistent",
    "DOCKER_HOST": "unix:///var/run/docker.sock",
}
BRIDGE = Path(__file__).with_name("bridge.py")
MAX_LINE = 12 * 1024**2
_AGY_SLOT = threading.Lock()


def endpoint(provider: str, route: str) -> tuple[str, dict[str, str]]:
    """Never forward user-selected hosts, redirects, paths or headers."""
    if provider == "codex" and route == "/v1/responses":
        key = os.environ.get("FORGECRUISE_OPENAI_API_KEY")
        if key:
            return "https://api.openai.com" + route, {"Authorization": "Bearer " + key}
    raise InfraError("Model endpoint not permitted or explicit model key missing")


def relay(provider: str, route: str, body: str, pipe: BinaryIO, stop: threading.Event) -> None:
    try:
        url, headers = endpoint(provider, route)
        headers["content-type"] = "application/json"
        with httpx.stream(
            "POST",
            url,
            headers=headers,
            content=base64.b64decode(body, validate=True),
            trust_env=False,
            follow_redirects=False,
            timeout=60,
        ) as res:
            pipe.write(
                json.dumps([res.status_code, res.headers.get("content-type")]).encode() + b"\n"
            )
            for chunk in res.iter_bytes():
                if stop.is_set():
                    return
                pipe.write(base64.b64encode(chunk) + b"\n")
                pipe.flush()
            pipe.write(b"\n")
            pipe.flush()
    except (ValueError, TypeError, httpx.HTTPError, InfraError, OSError):
        stop.set()


@dataclass
class Output:
    code: int = -1
    wall_ms: int = 0
    tokens_used: int = 0
    log: bytes = b""
    message: str = ""
    session: str = ""
    error: str = ""
    events: list[str] = field(default_factory=list)

    def meter(self, tokens: int) -> None:
        if type(tokens) is not int or tokens < 0:
            raise ValueError("Invalid token count")
        self.tokens_used += tokens

    def agy_event(self, raw: bytes) -> None:
        obj = json.loads(raw)
        kind = obj["event"]
        if kind not in ("init", "step_update", "result") or "result" in self.events:
            raise ValueError("Unexpected agy event")
        self.events.append(kind)
        record = obj[kind]
        session = record["conversation_id"]
        if (
            not isinstance(session, str)
            or not session
            or (self.session and session != self.session)
        ):
            raise ValueError("Mismatched agy conversation")
        self.session = session
        if kind == "result":
            if record["status"] != "SUCCESS":
                self.error = "Antigravity returned failure"
            self.message = record.get("response", "")
            self.meter(record["usage"]["total_tokens"])

    def event(self, raw: str) -> None:
        obj = json.loads(raw)
        kind = obj["type"]
        if not isinstance(kind, str) or len(kind) > 80:
            raise ValueError("Invalid event type")
        self.events.append(kind)
        if kind == "thread.started":
            self.session = obj.get("thread_id") or obj.get("session_id", "")
        elif kind == "item.completed" and obj["item"]["type"] == "agent_message":
            self.message = obj["item"]["text"]
        elif kind == "turn.completed":
            usage = obj["usage"]
            self.meter(usage["input_tokens"])
            self.meter(usage["output_tokens"])
        elif kind in ("turn.failed", "error"):
            self.error = "Model returned failure"


def wall_limit(run: Run) -> int:
    return min(
        run.budget_limits.max_attempt_wall_ms,
        run.budget_limits.max_total_wall_ms - run.budget_usage.total_wall_ms,
    )


def token_limit(run: Run) -> int:
    limits, usage = run.budget_limits, run.budget_usage
    available = limits.max_tokens - usage.total_tokens
    if limits.unit_price_per_1k_tokens and limits.max_cost_amount is not None:
        amount = limits.max_cost_amount - usage.total_cost_amount
        available = min(available, int(amount * 1000 / limits.unit_price_per_1k_tokens))
    return available


def command(
    name: str, image: str, root: Path, argv: list[str], readonly: bool, model: bool
) -> list[str]:
    if (
        sys.platform != "linux"
        or os.getuid() == 0
        or os.getgid() == 0
        or not root.is_absolute()
        or any(x in str(root) for x in [",", '"', "\n"])
    ):
        raise InfraError("Requires a non-root Linux identity and safe absolute bind path")
    mount = f"type=bind,src={root},dst=/work,bind-recursive=disabled"
    if readonly:
        mount += ",readonly"
    args = [
        "docker",
        "run",
        "--name",
        name,
        "--rm",
        "--pull=never",
        "--init",
        "--read-only",
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--pids-limit=256",
        "--memory=2g",
        "--cpus=2",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,size=512m,mode=1777",
        "--workdir",
        "/work",
        "--mount",
        mount,
        "--env",
        "HOME=/tmp",
        "--env",
        "TMPDIR=/tmp",
        "--env",
        "XDG_CACHE_HOME=/tmp/cache",
        "--env",
        "PYTHONDONTWRITEBYTECODE=1",
        "--env",
        "GIT_CONFIG_COUNT=1",
        "--env",
        "GIT_CONFIG_KEY_0=core.hooksPath",
        "--env",
        "GIT_CONFIG_VALUE_0=/dev/null",
        "--env",
        "GIT_TERMINAL_PROMPT=0",
    ]
    if model:
        args.append("-i")
        argv = ["python3", "-I", "-c", BRIDGE.read_text(), *argv]
    return [*args, "--entrypoint", argv[0], image, *argv[1:]]


def image_id(image: str) -> str:
    try:
        config = json.loads(
            subprocess.check_output(
                ["docker", "image", "inspect", "--", image],
                env=ENV,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        )[0]
        if config["Os"] == "linux" and not config["Config"].get("Volumes"):
            return config["Id"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError):
        pass
    raise InfraError(f"Local Linux Docker image unavailable or declares volumes: {image}")


def terminate(proc: subprocess.Popen, name: str) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(5)
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
    subprocess.run(["docker", "rm", "--force", name], env=ENV, capture_output=True, timeout=10)


class Docker:
    def __init__(self, label: str = ""):
        self.label = label
        self.image = os.environ.get("FORGECRUISE_IMAGE", "forgecruise-worker:local")
        self.agent_image = os.environ.get("FORGECRUISE_AGENT_IMAGE", "forgecruise-agents:local")
        self.active: dict[str, threading.Event] = {}
        self.silence = int(os.environ.get("FORGECRUISE_SILENCE_MS", "120000"))

    def stop(self, key: str) -> None:
        if flag := self.active.get(key):
            flag.set()

    def run(
        self,
        key: str,
        image: str,
        root: Path,
        argv: list[str],
        readonly: bool,
        run: Run,
        provider: str = "",
        elapsed: int = 0,
    ) -> Output:
        stop = self.active[key] = threading.Event()
        locked = False
        try:
            if provider == "antigravity":
                # Inspect and attach under one lock. No peer agent may share the auth volume
                # or reach a sibling session through the dedicated proxy bridge.
                while not _AGY_SLOT.acquire(timeout=0.1):
                    if stop.is_set():
                        raise InfraError("Cancelled while awaiting Antigravity isolation")
                locked = True
            if stop.is_set():
                raise InfraError("Execution cancelled")
            return self._launch(image, root, argv, readonly, run, provider, elapsed, stop)
        finally:
            self.active.pop(key, None)
            if locked:
                _AGY_SLOT.release()

    def _launch(
        self,
        image: str,
        root: Path,
        argv: list[str],
        readonly: bool,
        run: Run,
        provider: str,
        elapsed: int,
        stop: threading.Event,
    ) -> Output:
        limit = wall_limit(run) - elapsed
        tokens = token_limit(run)
        if limit <= 0 or tokens <= 0:
            raise BudgetExhaustedError("No remaining execution budget")
        name = "fc-" + uuid.uuid4().hex
        args = command(name, image, root, argv, readonly, provider == "codex")
        if provider == "antigravity":
            args = configure(args, ENV)
        if self.label:
            args[2:2] = ["--label", self.label]
        start = last = time.monotonic()
        result = Output()
        lines: queue.Queue[bytes] = queue.Queue(maxsize=128)
        try:
            proc = subprocess.Popen(
                args,
                env=ENV,
                start_new_session=True,
                stdin=subprocess.PIPE if provider == "codex" else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL if provider else subprocess.STDOUT,
            )
        except OSError as exc:
            raise InfraError("Unable to start Linux Docker") from exc

        def read() -> None:
            assert proc.stdout
            while not stop.is_set():
                chunk = proc.stdout.readline(MAX_LINE) if provider else proc.stdout.read1(16384)
                while not stop.is_set():
                    try:
                        lines.put(chunk, timeout=0.1)
                        break
                    except queue.Full:
                        continue
                if not chunk:
                    return

        threading.Thread(target=read, daemon=True).start()
        size = 0
        sender = None
        try:
            while True:
                now = time.monotonic()
                if stop.is_set():
                    result.error = "Cancelled or relay failed"
                    break
                if (now - start) * 1000 >= limit or (now - last) * 1000 >= self.silence:
                    result.error = "Watchdog timeout"
                    break
                try:
                    raw = lines.get(timeout=0.05)
                except queue.Empty:
                    continue
                if not raw:
                    result.code = proc.wait(timeout=5)
                    break
                last = time.monotonic()
                size += len(raw)
                if size > 64 * 1024**2 or len(raw) >= MAX_LINE:
                    result.error = "Output cap exceeded"
                    break
                if not provider:
                    result.log = (result.log + raw)[-(1024**2) :]
                    continue
                if provider == "antigravity":
                    result.agy_event(raw)
                    if result.tokens_used >= tokens:
                        result.error = "Token or cost budget exhausted"
                        break
                    continue
                kind, payload = json.loads(raw)
                if kind == "event":
                    result.event(payload)
                    if result.tokens_used >= tokens:
                        result.error = "Token or cost budget exhausted"
                        break
                elif kind == "post":
                    if sender and sender.is_alive():
                        raise ValueError("Concurrent requests not supported")
                    route, body = payload
                    endpoint(provider, route)
                    sender = threading.Thread(
                        target=relay, args=(provider, route, body, proc.stdin, stop), daemon=True
                    )
                    sender.start()
                else:
                    raise ValueError("Malformed model stream")
        except (ValueError, TypeError, KeyError, AttributeError, subprocess.TimeoutExpired):
            result.error = "Invalid model stream or container failure"
        finally:
            stop.set()
            if proc.poll() is None or result.code < 0:
                terminate(proc, name)
            if proc.stdout:
                proc.stdout.close()
            if proc.stdin:
                proc.stdin.close()
        result.wall_ms = max(1, int((time.monotonic() - start) * 1000))
        if provider == "antigravity" and "result" not in result.events:
            result.error = result.error or (
                "No agy result: check isolated authentication, sandbox and proxy"
            )
        if provider and not result.tokens_used:
            result.error = result.error or "Missing provider usage"
        return result
