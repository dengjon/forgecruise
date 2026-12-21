#!/usr/bin/env python3
"""Build and run a local ForgeCruise Web preview with live reload or production bundle."""

from __future__ import annotations

import argparse
import ctypes
import errno
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT / "web"
LOOPBACK = "127.0.0.1"
DEFAULT_DEV_PORT = 5173
DEFAULT_API_PORT = 8787
MIN_NODE_MAJOR = 20
RECOMMENDED_NODE_MAJOR = 22


@dataclass(frozen=True)
class PreviewCredentials:
    project_id: str
    admin_id: str
    admin_token: str
    engineer_id: str
    engineer_token: str
    seeded: bool


def _reexec_in_venv_if_needed() -> None:
    """Switch to the repository virtualenv if launched with a bare system Python."""
    try:
        import uvicorn  # noqa: F401

        import forgecruise  # noqa: F401
    except ImportError:
        venv_root = Path(os.environ.get("FORGECRUISE_VENV") or (ROOT / ".venv"))
        candidate = venv_root / "bin" / "python"
        if candidate.is_file() and candidate.resolve() != Path(sys.executable).resolve():
            os.execv(str(candidate), [str(candidate), *sys.argv])
        raise SystemExit(
            "ForgeCruise Python dependencies are missing. "
            "Activate .venv (`source .venv/bin/activate`) or run `bash tools/setup-cloud.sh` first."
        ) from None


def validate_options(
    *,
    mode: str,
    seed: str,
    state_dir: Path | None,
    port: int,
    api_port: int,
    repo_root: Path = ROOT,
) -> Path | None:
    """Validate CLI options and enforce loopback/state-dir safety boundaries."""
    if mode not in ("dev", "build"):
        raise ValueError(f"Unsupported mode: {mode!r}")
    if seed not in ("demo", "empty"):
        raise ValueError(f"Unsupported seed: {seed!r}")
    for name, value in (("port", port), ("api-port", api_port)):
        if not (1 <= value <= 65535):
            raise ValueError(f"--{name} must be between 1 and 65535")
    if mode == "dev" and port == api_port:
        raise ValueError("In dev mode, --port (Vite) and --api-port (FastAPI) must differ")
    if state_dir is None:
        return None
    resolved = state_dir.expanduser().resolve()
    if resolved.is_relative_to(repo_root.resolve()):
        raise ValueError("Keep runtime state outside the repository")
    if not (resolved / "config.json").is_file():
        raise ValueError(
            f"No initialized ForgeCruise instance found in {resolved}. "
            "Run `forgecruise init` first or omit --state-dir for an ephemeral preview."
        )
    return resolved


def check_port_available(port: int, host: str = LOOPBACK) -> None:
    """Fail fast with a clear message if a loopback port is already bound."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError as exc:
            raise RuntimeError(
                f"Port {host}:{port} is already in use. "
                "Choose another port via --port / --api-port."
            ) from exc


def parse_node_major(version_output: str) -> int:
    text = version_output.strip().lstrip("v")
    major_str = text.split(".", 1)[0]
    if not major_str.isdigit():
        raise RuntimeError(f"Unexpected Node.js version output: {version_output!r}")
    return int(major_str)


def should_use_watch_polling(force_poll: bool = False) -> bool:
    """Use polling when requested or when Linux inotify user instances lack headroom."""
    if force_poll or os.environ.get("FORGECRUISE_WATCH_POLLING") == "1":
        return True
    if not sys.platform.startswith("linux"):
        return False
    fds: list[int] = []
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        for _ in range(16):
            fd = libc.inotify_init1(0)
            if fd < 0:
                return ctypes.get_errno() in (errno.EMFILE, errno.ENFILE)
            fds.append(fd)
        return False
    except OSError:
        return False
    finally:
        for fd in fds:
            os.close(fd)


def check_node_toolchain(web_dir: Path = WEB_DIR, *, install: bool = False) -> tuple[str, str]:
    """Verify Node.js / npm availability, minimum version, and web/node_modules."""
    node = shutil.which("node")
    npm = shutil.which("npm")
    if not node or not npm:
        raise RuntimeError("Node.js 22 and npm are required to build or run the Web preview.")
    proc = subprocess.run(
        [node, "-p", "process.versions.node"],
        check=True,
        capture_output=True,
        text=True,
    )
    version = proc.stdout.strip()
    major = parse_node_major(version)
    if major < MIN_NODE_MAJOR:
        raise RuntimeError(
            f"Node.js v{version} is too old for Vite 7 (requires >= {MIN_NODE_MAJOR}, "
            f"recommended v{RECOMMENDED_NODE_MAJOR}). Switch to Node.js {RECOMMENDED_NODE_MAJOR} "
            "and retry."
        )
    if not (web_dir / "node_modules").is_dir():
        if install:
            print("[preview] web/node_modules missing; running `npm ci`...", flush=True)
            subprocess.run([npm, "ci"], cwd=web_dir, check=True)
        else:
            raise RuntimeError(
                "web/node_modules is missing. Re-run with `--install` or run `(cd web && npm ci)`."
            )
    return node, npm


def build_web(npm: str, web_dir: Path = WEB_DIR) -> Path:
    """Build web/dist via `npm run build` and verify index.html exists."""
    print("[preview] Building Web bundle (`npm run build`)...", flush=True)
    subprocess.run([npm, "run", "build"], cwd=web_dir, check=True)
    dist = web_dir / "dist"
    if not (dist / "index.html").is_file():
        raise RuntimeError(f"Build succeeded but {dist / 'index.html'} was not produced.")
    return dist


def seed_demo_data(
    engine: Any,
    *,
    repo_path: str,
    project_id: str = "demo",
    seed: str = "demo",
    admin_token: str | None = None,
    engineer_token: str | None = None,
) -> PreviewCredentials:
    """Initialize an ephemeral simulation project and optionally populate all three views."""
    from forgecruise.api.auth import enroll
    from forgecruise.models import (
        Actor,
        ActorRole,
        BudgetLimits,
        Clause,
        DecisionAction,
        PlanDraft,
    )

    engine.create_project(
        project_id=project_id,
        name="ForgeCruise 演示工作台",
        repo_path=repo_path,
        vcs_adapter="simulation",
        solo_mode_allowed=True,
    )
    resolved_admin = admin_token or secrets.token_urlsafe(24)
    resolved_engineer = engineer_token or secrets.token_urlsafe(24)
    enroll(engine, "bob", "bob@example.invalid", "admin", token=resolved_admin)
    enroll(engine, "alice", "alice@example.invalid", "engineer", token=resolved_engineer)

    if seed == "empty":
        return PreviewCredentials(
            project_id=project_id,
            admin_id="bob",
            admin_token=resolved_admin,
            engineer_id="alice",
            engineer_token=resolved_engineer,
            seeded=False,
        )

    alice = Actor(actor_id="alice", role=ActorRole.ENGINEER, git_identity="alice@example.invalid")
    bob = Actor(actor_id="bob", role=ActorRole.ADMIN, git_identity="bob@example.invalid")

    # 1) Review view: collaborative draft with clauses and an open review comment.
    engine.create_plan(
        project_id=project_id,
        plan_id="cache-policy",
        actor=alice,
        draft=PlanDraft(
            title="缓存失效与回源策略",
            summary="统一 TTL 过期与热点并发回源保护，避免缓存击穿。",
            non_goals=["不引入外部分布式锁集群"],
            inputs_outputs=["输入：缓存键与 TTL 配置；输出：回源结果与命中指标"],
            risks=["热点键集中失效时需限制并发回源数"],
            designated_acceptor="bob",
            clauses=[
                Clause(
                    clause_id="C1",
                    title="过期后回源刷新",
                    description="当条目超过 TTL 时触发单次同步回源并写回新值。",
                    acceptance_criteria=["TTL=0 时必回源", "回源失败不覆写有效旧值"],
                    examples=["GET /items/42 (expired) -> upstream 200 -> cache refresh"],
                ),
                Clause(
                    clause_id="C2",
                    title="并发击穿保护",
                    description="同键并发未命中请求合并为一次上游调用。",
                    acceptance_criteria=["10 路并发仅触发 1 次上游查询"],
                    examples=["singleflight(key='items:42')"],
                ),
            ],
        ),
    )
    engine.add_comment(
        plan_id="cache-policy",
        clause_id="C1",
        body="建议在验收示例里补充上游超时降级行为。",
        blocking=False,
        actor=bob,
    )

    # 2) Review view: frozen proposed revision awaiting approval.
    engine.create_plan(
        project_id=project_id,
        plan_id="auth-audit",
        actor=alice,
        draft=PlanDraft(
            title="令牌轮换与审计日志",
            summary="记录个人令牌轮换与越权拒绝事件，确保审计链可回溯。",
            designated_acceptor="bob",
            clauses=[
                Clause(
                    clause_id="C1",
                    title="轮换后旧令牌立即失效",
                    description="成员轮换令牌后，旧令牌访问 /v1/* 返回 401。",
                    acceptance_criteria=["旧令牌返回 401", "新令牌返回 200"],
                ),
                Clause(
                    clause_id="C2",
                    title="审计日志不落盘明文凭据",
                    description="事件流仅记录操作者与摘要，不输出原始令牌。",
                    acceptance_criteria=["日志正则扫描零明文命中"],
                ),
            ],
        ),
    )
    engine.create_revision(plan_id="auth-audit", actor=alice)

    # 3) Pipeline & Acceptance views: approved and driven to Ready with signed bundle.
    engine.create_plan(
        project_id=project_id,
        plan_id="delivery-demo",
        actor=alice,
        draft=PlanDraft(
            title="健康检查聚合接口",
            summary="汇总控制面、对象库与事件流状态，用于交付验收演示。",
            designated_acceptor="bob",
            clauses=[
                Clause(
                    clause_id="C1",
                    title="返回各子系统健康状态",
                    description="聚合检查数据库、对象库和调度器状态。",
                    acceptance_criteria=["全部健康返回 200", "任一异常标明原因"],
                    examples=["GET /healthz -> status=ok"],
                ),
                Clause(
                    clause_id="C2",
                    title="超时保护与明确错误码",
                    description="单子项超时在预算内中止并返回可读提示。",
                    acceptance_criteria=["响应耗时 < 500ms"],
                ),
            ],
        ),
    )
    delivery_rev = engine.create_revision(plan_id="delivery-demo", actor=alice)
    _, delivery_run, _ = engine.approve_revision(
        revision_id=delivery_rev.revision_id,
        expected_digest=delivery_rev.content_digest,
        actor=bob,
    )
    engine.drive_run(delivery_run.run_id, actor=bob)

    # 4) Pipeline exception view: returned with zero repair budget -> Blocked(budget_exhausted).
    engine.create_plan(
        project_id=project_id,
        plan_id="budget-demo",
        actor=alice,
        draft=PlanDraft(
            title="重试上限与熔断保护",
            summary="限制瞬时错误重试次数，演示预算耗尽异常与管理员增量授权恢复。",
            designated_acceptor="bob",
            budget_limits=BudgetLimits(max_repair_rounds=0),
            clauses=[
                Clause(
                    clause_id="C1",
                    title="瞬时错误最多重试 2 次",
                    description="超过上限后立即进入熔断并报告根因。",
                    acceptance_criteria=["第 3 次失败后停止重试"],
                ),
            ],
        ),
    )
    budget_rev = engine.create_revision(plan_id="budget-demo", actor=alice)
    _, budget_run, _ = engine.approve_revision(
        revision_id=budget_rev.revision_id,
        expected_digest=budget_rev.content_digest,
        actor=bob,
    )
    engine.drive_run(budget_run.run_id, actor=bob)
    budget_bundles = engine.repo.list_bundles(budget_run.run_id)
    if not budget_bundles:
        raise RuntimeError("Expected budget-demo to produce a Ready evidence bundle")
    latest_bundle = budget_bundles[-1]
    engine.decide_bundle(
        bundle_id=latest_bundle.bundle_id,
        expected_digest=latest_bundle.bundle_digest,
        action=DecisionAction.RETURN,
        actor=bob,
        clauses=["C1"],
        actual="重试 4 次后才退出",
        expected="最多重试 2 次后熔断",
        reason="演示预算耗尽后的异常抽屉与管理员增量授权流程",
    )

    return PreviewCredentials(
        project_id=project_id,
        admin_id="bob",
        admin_token=resolved_admin,
        engineer_id="alice",
        engineer_token=resolved_engineer,
        seeded=True,
    )


def wait_http_ready(
    url: str,
    *,
    timeout: float = 20.0,
    process: subprocess.Popen[Any] | None = None,
) -> None:
    """Poll a local loopback URL (ignoring system proxies) until HTTP 200 or failure."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise RuntimeError(f"Subprocess exited early with code {process.returncode}")
        try:
            with opener.open(url, timeout=1.0) as resp:
                if 200 <= resp.status < 400:
                    return
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
        time.sleep(0.15)
    raise RuntimeError(f"Timed out waiting for {url} to become ready ({last_error})")


def _start_uvicorn_thread(app: Any, host: str, port: int) -> tuple[Any, threading.Thread]:
    import uvicorn

    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="warning",
        timeout_graceful_shutdown=2,
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # Main thread coordinates shutdown.
    thread = threading.Thread(target=server.run, name="forgecruise-preview-api", daemon=True)
    thread.start()
    return server, thread


def _terminate_process_group(proc: subprocess.Popen[Any], *, timeout: float = 5.0) -> None:
    """Terminate a child process and its entire session/process group cleanly."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        proc.wait(timeout=timeout)


def _print_banner(
    *,
    mode: str,
    preview_url: str,
    api_url: str,
    state_dir: Path,
    ephemeral: bool,
    credentials: PreviewCredentials | None,
) -> None:
    line = "=" * 64
    mode_label = (
        "dev (Vite 热更新 + /v1 反向代理)"
        if mode == "dev"
        else "build (FastAPI 直接托管 web/dist 生产产物)"
    )
    print(f"\n{line}", flush=True)
    print("  ForgeCruise Web 本地预览已就绪", flush=True)
    print(line, flush=True)
    print(f"  运行模式 : {mode_label}", flush=True)
    print(f"  预览地址 : {preview_url}", flush=True)
    if preview_url != api_url:
        print(f"  后端 API : {api_url}", flush=True)
    if ephemeral:
        print(f"  状态目录 : {state_dir} (临时目录，退出自动清理)", flush=True)
    else:
        print(f"  状态目录 : {state_dir} (已有实例，退出保留)", flush=True)
    if credentials is not None:
        seed_note = "已预置三视图示例数据" if credentials.seeded else "空白模拟实例"
        print(f"  示例数据 : {seed_note}", flush=True)
        print("  登录令牌 (复制到页面「个人令牌」输入框):", flush=True)
        print(f"    管理员/验收人 ({credentials.admin_id}) : {credentials.admin_token}", flush=True)
        print(
            f"    工程师/提交人 ({credentials.engineer_id}) : {credentials.engineer_token}",
            flush=True,
        )
    else:
        print(f"  管理员令牌文件 : {state_dir / 'admin.token'}", flush=True)
    if mode == "dev":
        print(
            "  提示 : 修改 web/src/style.css 自动无刷新生效；修改 .tsx 自动刷新页面。",
            flush=True,
        )
    print("  按 Ctrl+C 停止服务并清理临时资源。", flush=True)
    print(f"{line}\n", flush=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build and preview the ForgeCruise Web UI locally.",
    )
    parser.add_argument(
        "--mode",
        choices=["dev", "build"],
        default="dev",
        help="dev: Vite live-reload proxy (default); build: npm run build + FastAPI static serve",
    )
    parser.add_argument(
        "--seed",
        choices=["demo", "empty"],
        default="demo",
        help="demo: pre-populate all three views (default); empty: start blank simulation",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="Attach to an existing initialized instance outside the repo (disables seeding)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"Preview port (default: {DEFAULT_DEV_PORT} in dev, {DEFAULT_API_PORT} in build)",
    )
    parser.add_argument(
        "--api-port",
        type=int,
        default=DEFAULT_API_PORT,
        help=f"FastAPI backend port in dev mode (default: {DEFAULT_API_PORT})",
    )
    parser.add_argument(
        "--install",
        action="store_true",
        help="Run `npm ci` automatically if web/node_modules is missing",
    )
    parser.add_argument(
        "--skip-build",
        action="store_true",
        help="In build mode, skip `npm run build` if web/dist/index.html already exists",
    )
    parser.add_argument(
        "--poll",
        action="store_true",
        help="Use polling file watcher in dev mode (also enabled automatically if inotify is full)",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        help="Open the preview URL in the default browser once ready",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    _reexec_in_venv_if_needed()
    args = build_parser().parse_args(argv)
    preview_port = args.port or (DEFAULT_DEV_PORT if args.mode == "dev" else DEFAULT_API_PORT)
    api_port = args.api_port if args.mode == "dev" else preview_port

    try:
        attached_state = validate_options(
            mode=args.mode,
            seed=args.seed,
            state_dir=args.state_dir,
            port=preview_port,
            api_port=api_port,
        )
        need_npm = args.mode == "dev" or not (
            args.skip_build and (WEB_DIR / "dist" / "index.html").is_file()
        )
        npm = ""
        if need_npm:
            _, npm = check_node_toolchain(WEB_DIR, install=args.install)
        elif not (WEB_DIR / "dist" / "index.html").is_file():
            raise RuntimeError("web/dist/index.html is missing; omit --skip-build to build it.")

        check_port_available(api_port)
        if args.mode == "dev":
            check_port_available(preview_port)
        if args.mode == "build" and need_npm:
            build_web(npm, WEB_DIR)
    except (ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    from forgecruise.api.app import create_app
    from forgecruise.runtime import build_local_engine, exclusive, lifespan

    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    prev_sigint = signal.signal(signal.SIGINT, _handle_signal)
    prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)

    vite_proc: subprocess.Popen[Any] | None = None
    uvicorn_server: Any = None
    uvicorn_thread: threading.Thread | None = None

    try:
        with ExitStack() as stack:
            credentials: PreviewCredentials | None = None
            if attached_state is None:
                tmp_dir = stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="forgecruise-preview-")
                )
                state_path = Path(tmp_dir)
                state_path.chmod(0o700)
                engine = build_local_engine(state_path, initialize=True)
                stack.callback(engine.repo.close)
                credentials = seed_demo_data(
                    engine,
                    repo_path=str(state_path),
                    seed=args.seed,
                    admin_token=os.environ.get("FORGECRUISE_PREVIEW_ADMIN_TOKEN") or None,
                    engineer_token=os.environ.get("FORGECRUISE_PREVIEW_ENGINEER_TOKEN") or None,
                )
                app = create_app(engine)
            else:
                state_path = attached_state
                stack.enter_context(exclusive(state_path))
                engine = build_local_engine(state_path)
                stack.callback(engine.repo.close)
                app = create_app(
                    engine,
                    paused=(state_path / "paused").exists(),
                    lifespan=lifespan,
                )

            api_url = f"http://{LOOPBACK}:{api_port}"
            preview_url = f"http://{LOOPBACK}:{preview_port}"
            uvicorn_server, uvicorn_thread = _start_uvicorn_thread(app, LOOPBACK, api_port)
            wait_http_ready(f"{api_url}/healthz")

            if args.mode == "dev":
                env = {**os.environ, "FORGECRUISE_API_ORIGIN": api_url}
                if should_use_watch_polling(args.poll):
                    env["FORGECRUISE_WATCH_POLLING"] = "1"
                    if not args.poll:
                        print(
                            "[preview] Linux inotify limit reached; "
                            "enabling Vite polling file watcher.",
                            flush=True,
                        )
                vite_proc = subprocess.Popen(
                    [npm, "run", "dev", "--", "--host", LOOPBACK, "--port", str(preview_port)],
                    cwd=WEB_DIR,
                    env=env,
                    start_new_session=True,
                )
                wait_http_ready(preview_url, process=vite_proc)

            _print_banner(
                mode=args.mode,
                preview_url=f"{preview_url}/",
                api_url=f"{api_url}/",
                state_dir=state_path,
                ephemeral=attached_state is None,
                credentials=credentials,
            )
            if args.open:
                webbrowser.open(f"{preview_url}/")

            while not stop_event.is_set():
                if vite_proc is not None and vite_proc.poll() is not None:
                    print(
                        f"[preview] Vite exited with code {vite_proc.returncode}. Stopping.",
                        file=sys.stderr,
                    )
                    return vite_proc.returncode or 1
                if uvicorn_thread is not None and not uvicorn_thread.is_alive():
                    print("[preview] FastAPI server stopped unexpectedly.", file=sys.stderr)
                    return 1
                stop_event.wait(0.25)

            print("\n[preview] Shutting down...", flush=True)
            return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        if vite_proc is not None:
            _terminate_process_group(vite_proc)
        if uvicorn_server is not None:
            uvicorn_server.should_exit = True
        if uvicorn_thread is not None and uvicorn_thread.is_alive():
            uvicorn_thread.join(timeout=3)
            if uvicorn_thread.is_alive() and uvicorn_server is not None:
                uvicorn_server.force_exit = True
                uvicorn_thread.join(timeout=2)
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)


if __name__ == "__main__":
    raise SystemExit(main())
