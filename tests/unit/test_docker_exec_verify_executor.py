"""Unit and live-Docker tests for FEAT-068: `DockerExecVerifyExecutor`."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
import shutil
import signal
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from forgecruise.config import (
    ContainerMountMapping,
    VerifyExecutorConfig,
    VerifyExecutorMode,
)
from forgecruise.verify_executors import (
    _DOCKER_EXEC_CLEANUP_SCRIPT,
    _DOCKER_EXEC_INNER_SCRIPT,
    _DOCKER_EXEC_OUTER_SCRIPT,
    _DOCKER_EXEC_PY_SETSID,
    DockerExecVerifyExecutor,
    VerifyExecutionRequest,
    inspect_docker_image_id,
    probe_docker_daemon_version,
    resolve_docker_bin,
)
from forgecruise.workspace import (
    BoundedSubprocessResult,
    GitWorktreeSandbox,
    VerifyContext,
    WorkspaceError,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _parse_env_file(path: Path) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        k, sep, v = line.partition("=")
        assert sep == "=", f"Malformed env-file line: {line!r}"
        parsed[k] = v
    return parsed


def _extract_flag_values(cmd: list[str], flag: str) -> list[str]:
    vals: list[str] = []
    for idx, tok in enumerate(cmd):
        if tok == flag and idx + 1 < len(cmd):
            vals.append(cmd[idx + 1])
    return vals


def _inspect_payload(
    *,
    running: bool = True,
    paused: bool = False,
    restarting: bool = False,
    status: str = "running",
    mounts: list[dict[str, Any]] | None = None,
) -> str:
    return json.dumps(
        {
            "Id": "0123456789abcdef" * 4,
            "State": {
                "Status": status,
                "Running": running,
                "Paused": paused,
                "Restarting": restarting,
            },
            "Mounts": mounts or [],
        }
    )


def test_docker_exec_live_inspect_longest_prefix_env_file_argv_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify longest-prefix mount mapping, 0600 env-file, explicit -w/-u, and reuse flags."""
    outer_host = tmp_path / "workspace"
    inner_host = outer_host / "fast-scratch"
    checkout = inner_host / "run-001"
    checkout.mkdir(parents=True)
    (checkout / ".git").write_text("gitdir: /host/secret/.git/worktrees/x\n", encoding="utf-8")

    inspect_json = _inspect_payload(
        mounts=[
            {
                "Type": "bind",
                "Source": str(outer_host),
                "Destination": "/workspace",
                "RW": True,
            },
            {
                "Type": "bind",
                "Source": str(inner_host),
                "Destination": "/fast",
                "RW": True,
            },
        ]
    )

    captured: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> BoundedSubprocessResult:
        if cmd[1] == "inspect":
            assert cmd == [
                "/usr/bin/docker",
                "inspect",
                "--format",
                "{{json .}}",
                "--",
                "dev-box",
            ]
            return BoundedSubprocessResult(0, inspect_json + "\n", "", 4)
        if cmd[1] == "exec":
            env_files = _extract_flag_values(cmd, "--env-file")
            assert len(env_files) == 1
            env_file = Path(env_files[0])
            ephemeral_dir = env_file.parent
            assert stat.S_IMODE(ephemeral_dir.stat().st_mode) == 0o700
            assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
            captured.append(
                {
                    "cmd": list(cmd),
                    "env_file": env_file,
                    "ephemeral_dir": ephemeral_dir,
                    "env_contents": _parse_env_file(env_file),
                    "docker_cli_env": dict(kwargs.get("env") or {}),
                }
            )
            return BoundedSubprocessResult(0, "exec-ok\n", "", 10)
        raise AssertionError(f"Unexpected docker command: {cmd}")

    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b: "/usr/bin/docker"
    )
    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", fake_run)

    cfg = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_EXEC,
        container="dev-box",
        mount_mappings=[
            ContainerMountMapping(host_prefix=str(outer_host), container_prefix="/workspace"),
            ContainerMountMapping(host_prefix=str(inner_host), container_prefix="/fast"),
        ],
        shell="/bin/bash",
        entrypoint_prefix=["/usr/bin/env", "--"],
        user="1001:1002",
    )
    executor = DockerExecVerifyExecutor(cfg, prepend_worktree_pythonpath=True)
    assert executor.mode == VerifyExecutorMode.DOCKER_EXEC
    assert executor.requires_clean_detached_checkout is True
    assert executor.runtime_identity() is None
    assert executor.allows_same_host_reuse() is False
    assert executor.allows_cross_host_reuse() is False

    verify_ctx = VerifyContext(
        target_branch="main",
        base_sha="a" * 40,
        head_sha="b" * 40,
        spec_id="FEAT-068",
        spec_kind="feat",
        verify_stage="dispatch",
        verify_profile="default",
    )
    req = VerifyExecutionRequest(
        checkout_path=checkout,
        verify_cmd="pytest -q && echo '$FORGECRUISE_WORKTREE_DIR'",
        env={
            "PATH": "/host/venv/bin:/usr/bin",
            "VIRTUAL_ENV": "/host/venv",
            "HOME": "/tmp/host-home",
            "PYTHONPATH": "/host/checkout:/host/site",
            "FORGECRUISE_WORKTREE_DIR": str(checkout),
            "FORGECRUISE_REPO_DIR": "/host/secret-repo",
            "FORGECRUISE_STATE_DIR": "/host/secret-state",
            "HTTP_PROXY": "http://127.0.0.1:7890",
            "NO_PROXY": "localhost,127.0.0.1",
            "CUSTOM_PASSTHROUGH": "val-123",
            "GITHUB_TOKEN": "ghp_secret_must_strip",
        },
        timeout_sec=60.0,
        verify_context=verify_ctx,
        project_id="forgecruise",
    )

    res = executor.execute(req)
    assert res.returncode == 0
    assert res.stdout == "exec-ok\n"
    assert len(captured) == 1

    rec = captured[0]
    cmd = rec["cmd"]
    # Ephemeral env-file and dir deleted in finally:
    assert not rec["env_file"].exists()
    assert not rec["ephemeral_dir"].exists()

    # Longest-prefix matched `/fast/run-001`; explicit -w and -u; never -e/--env
    assert _extract_flag_values(cmd, "-w") == ["/fast/run-001"]
    assert _extract_flag_values(cmd, "-u") == ["1001:1002"]
    assert "-e" not in cmd
    assert "--env" not in cmd
    assert not any(tok.startswith("-e=") or tok.startswith("--env=") for tok in cmd)

    # Exact tail preserves entrypoint_prefix + shell -c verify_cmd
    assert cmd[-5:] == [
        "/usr/bin/env",
        "--",
        "/bin/bash",
        "-c",
        "pytest -q && echo '$FORGECRUISE_WORKTREE_DIR'",
    ]

    cenv = rec["env_contents"]
    assert cenv["FORGECRUISE_WORKTREE_DIR"] == "/fast/run-001"
    assert cenv["FORGECRUISE_VERIFY_EXECUTOR"] == "docker_exec"
    assert cenv["FORGECRUISE_PROJECT_ID"] == "forgecruise"
    assert cenv["FORGECRUISE_TARGET_BRANCH"] == "main"
    assert cenv["FORGECRUISE_BASE_SHA"] == "a" * 40
    assert cenv["FORGECRUISE_HEAD_SHA"] == "b" * 40
    assert cenv["FORGECRUISE_SPEC_ID"] == "FEAT-068"
    assert cenv["FORGECRUISE_SPEC_KIND"] == "feat"
    assert cenv["FORGECRUISE_VERIFY_STAGE"] == "dispatch"
    assert cenv["FORGECRUISE_VERIFY_PROFILE"] == "default"
    assert cenv["PYTHONPATH"] == "/fast/run-001"
    assert cenv["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert cenv["GIT_CONFIG_NOSYSTEM"] == "1"
    assert cenv["GIT_TERMINAL_PROMPT"] == "0"
    assert cenv["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert cenv["NO_PROXY"] == "localhost,127.0.0.1"
    assert cenv["CUSTOM_PASSTHROUGH"] == "val-123"
    assert len(cenv["FORGECRUISE_EXEC_NONCE"]) == 24

    for forbidden_key in (
        "FORGECRUISE_REPO_DIR",
        "FORGECRUISE_STATE_DIR",
        "PATH",
        "VIRTUAL_ENV",
        "HOME",
        "GITHUB_TOKEN",
    ):
        assert forbidden_key not in cenv


def test_docker_exec_default_user_and_fail_closed_inspect_mount_and_symlink_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject stopped/paused/missing containers, bad/RO/shadow/stale mounts, and symlinks."""
    mapped_host = tmp_path / "mapped"
    checkout = mapped_host / "wt"
    checkout.mkdir(parents=True)
    (checkout / ".git").write_text("gitdir: /host/repo/.git/worktrees/w\n", encoding="utf-8")

    unmapped_checkout = tmp_path / "unmapped" / "wt"
    unmapped_checkout.mkdir(parents=True)
    (unmapped_checkout / ".git").write_text(
        "gitdir: /host/repo/.git/worktrees/u\n", encoding="utf-8"
    )

    other_host = tmp_path / "other"
    other_host.mkdir()

    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b: "/usr/bin/docker"
    )
    inspect_resp: dict[str, BoundedSubprocessResult] = {}
    exec_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> BoundedSubprocessResult:
        if cmd[1] == "inspect":
            return inspect_resp["res"]
        if cmd[1] == "exec":
            exec_cmds.append(list(cmd))
            return BoundedSubprocessResult(0, "ok\n", "", 3)
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", fake_run)

    cfg = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_EXEC,
        container="dev-box",
        mount_mappings=[
            ContainerMountMapping(host_prefix=str(mapped_host), container_prefix="/ws")
        ],
    )
    executor = DockerExecVerifyExecutor(cfg, prepend_worktree_pythonpath=False)

    # 1. Default user passes explicit host uid:gid when config.user is None
    inspect_resp["res"] = BoundedSubprocessResult(
        0,
        _inspect_payload(
            mounts=[{"Type": "bind", "Source": str(mapped_host), "Destination": "/ws", "RW": True}]
        ),
        "",
        2,
    )
    res_ok = executor.execute(
        VerifyExecutionRequest(checkout_path=checkout, verify_cmd="true", env={}, timeout_sec=30.0)
    )
    assert res_ok.returncode == 0
    assert _extract_flag_values(exec_cmds[-1], "-u") == [f"{os.getuid()}:{os.getgid()}"]
    assert _extract_flag_values(exec_cmds[-1], "-w") == ["/ws/wt"]
    exec_cmds.clear()

    # 2. Missing container fails closed
    inspect_resp["res"] = BoundedSubprocessResult(1, "", "Error: No such object: dev-box", 2)
    with pytest.raises(WorkspaceError, match="could not be inspected"):
        executor.execute(
            VerifyExecutionRequest(
                checkout_path=checkout, verify_cmd="true", env={}, timeout_sec=30.0
            )
        )

    # 3. Stopped, paused, restarting containers all fail closed before exec
    for state_kwargs, expected_match in (
        ({"running": False, "status": "exited"}, "not running"),
        ({"running": True, "paused": True, "status": "paused"}, "paused"),
        ({"running": True, "restarting": True, "status": "restarting"}, "restarting"),
    ):
        inspect_resp["res"] = BoundedSubprocessResult(
            0,
            _inspect_payload(
                mounts=[
                    {"Type": "bind", "Source": str(mapped_host), "Destination": "/ws", "RW": True}
                ],
                **state_kwargs,
            ),
            "",
            2,
        )
        with pytest.raises(WorkspaceError, match=expected_match):
            executor.execute(
                VerifyExecutionRequest(
                    checkout_path=checkout, verify_cmd="true", env={}, timeout_sec=30.0
                )
            )

    # 4. Read-only bind mount fails closed
    inspect_resp["res"] = BoundedSubprocessResult(
        0,
        _inspect_payload(
            mounts=[{"Type": "bind", "Source": str(mapped_host), "Destination": "/ws", "RW": False}]
        ),
        "",
        2,
    )
    with pytest.raises(WorkspaceError, match="read-only"):
        executor.execute(
            VerifyExecutionRequest(
                checkout_path=checkout, verify_cmd="true", env={}, timeout_sec=30.0
            )
        )

    # 5. Mismatched live Source (container /ws actually mounted from other_host) fails closed
    inspect_resp["res"] = BoundedSubprocessResult(
        0,
        _inspect_payload(
            mounts=[{"Type": "bind", "Source": str(other_host), "Destination": "/ws", "RW": True}]
        ),
        "",
        2,
    )
    with pytest.raises(WorkspaceError, match="outside live bind mount Source"):
        executor.execute(
            VerifyExecutionRequest(
                checkout_path=checkout, verify_cmd="true", env={}, timeout_sec=30.0
            )
        )

    # 6. Mismatched live Destination (mounted at /different instead of /ws) fails closed
    inspect_resp["res"] = BoundedSubprocessResult(
        0,
        _inspect_payload(
            mounts=[
                {
                    "Type": "bind",
                    "Source": str(mapped_host),
                    "Destination": "/different",
                    "RW": True,
                }
            ]
        ),
        "",
        2,
    )
    with pytest.raises(WorkspaceError, match="no live mount backing"):
        executor.execute(
            VerifyExecutionRequest(
                checkout_path=checkout, verify_cmd="true", env={}, timeout_sec=30.0
            )
        )

    # 7. Nested non-bind shadow mount (tmpfs over /ws/wt) fails closed
    inspect_resp["res"] = BoundedSubprocessResult(
        0,
        _inspect_payload(
            mounts=[
                {"Type": "bind", "Source": str(mapped_host), "Destination": "/ws", "RW": True},
                {"Type": "tmpfs", "Source": "", "Destination": "/ws/wt", "RW": True},
            ]
        ),
        "",
        2,
    )
    with pytest.raises(WorkspaceError, match="non-bind mount"):
        executor.execute(
            VerifyExecutionRequest(
                checkout_path=checkout, verify_cmd="true", env={}, timeout_sec=30.0
            )
        )

    # 8. Stale non-existent bind mount Source fails closed
    inspect_resp["res"] = BoundedSubprocessResult(
        0,
        _inspect_payload(
            mounts=[
                {
                    "Type": "bind",
                    "Source": str(tmp_path / "deleted-host-dir"),
                    "Destination": "/ws",
                    "RW": True,
                }
            ]
        ),
        "",
        2,
    )
    with pytest.raises(WorkspaceError, match="stale mount"):
        executor.execute(
            VerifyExecutionRequest(
                checkout_path=checkout, verify_cmd="true", env={}, timeout_sec=30.0
            )
        )

    # 9. Unmapped checkout fails closed with worktree_root hint
    inspect_resp["res"] = BoundedSubprocessResult(
        0,
        _inspect_payload(
            mounts=[{"Type": "bind", "Source": str(mapped_host), "Destination": "/ws", "RW": True}]
        ),
        "",
        2,
    )
    with pytest.raises(WorkspaceError, match="worktree_root"):
        executor.execute(
            VerifyExecutionRequest(
                checkout_path=unmapped_checkout, verify_cmd="true", env={}, timeout_sec=30.0
            )
        )

    # 10. Symlink escapes: symlinked checkout, symlink parent component, symlinked host_prefix,
    #     and symlinked .git are all rejected before exec
    sym_checkout = mapped_host / "sym-wt"
    sym_checkout.symlink_to(other_host)
    with pytest.raises(WorkspaceError, match="symlink"):
        executor.execute(
            VerifyExecutionRequest(
                checkout_path=sym_checkout, verify_cmd="true", env={}, timeout_sec=30.0
            )
        )

    nested_via_sym = sym_checkout / "nested"
    (other_host / "nested").mkdir()
    (other_host / "nested" / ".git").write_text("gitdir: /tmp/x\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="symlink"):
        executor.execute(
            VerifyExecutionRequest(
                checkout_path=nested_via_sym, verify_cmd="true", env={}, timeout_sec=30.0
            )
        )

    sym_prefix = tmp_path / "sym-prefix"
    sym_prefix.symlink_to(mapped_host)
    sym_exec = DockerExecVerifyExecutor(
        VerifyExecutorConfig(
            mode=VerifyExecutorMode.DOCKER_EXEC,
            container="dev-box",
            mount_mappings=[
                ContainerMountMapping(host_prefix=str(sym_prefix), container_prefix="/ws")
            ],
        )
    )
    with pytest.raises(WorkspaceError, match="symlink"):
        sym_exec.execute(
            VerifyExecutionRequest(
                checkout_path=checkout, verify_cmd="true", env={}, timeout_sec=30.0
            )
        )

    sym_git_wt = mapped_host / "sym-git-wt"
    sym_git_wt.mkdir()
    (sym_git_wt / ".git").symlink_to(checkout / ".git")
    with pytest.raises(WorkspaceError, match="symlinked .git"):
        executor.execute(
            VerifyExecutionRequest(
                checkout_path=sym_git_wt, verify_cmd="true", env={}, timeout_sec=30.0
            )
        )

    # Zero `docker exec` invocations happened for any of the fail-closed cases!
    assert exec_cmds == []


def test_docker_exec_supervised_cancellation_protocol_and_unconfirmed_failure(
    temp_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Timeout/cancel/exception run bounded in-container cleanup; unconfirmed fails loudly."""
    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b: "/usr/bin/docker"
    )
    mapped_root = tmp_path / "mapped-root"
    scratch_root = mapped_root / "scratch"
    mapped_root.mkdir()

    cfg = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_EXEC,
        container="dev-box",
        mount_mappings=[
            ContainerMountMapping(host_prefix=str(mapped_root), container_prefix="/ws")
        ],
        user="1000:1000",
    )
    executor = DockerExecVerifyExecutor(cfg)

    from forgecruise.workspace import run_subprocess_bounded as real_run

    inspect_json = _inspect_payload(
        mounts=[{"Type": "bind", "Source": str(mapped_root), "Destination": "/ws", "RW": True}]
    )
    calls: list[list[str]] = []
    mode = {"scenario": "timeout_confirmed"}

    def fake_run(cmd: list[str], **kwargs: Any) -> BoundedSubprocessResult:
        if cmd[0] != "/usr/bin/docker":
            return real_run(cmd, **kwargs)
        calls.append(list(cmd))
        if cmd[1] == "inspect":
            return BoundedSubprocessResult(0, inspect_json + "\n", "", 2)
        if cmd[1] == "exec" and "fc-exec-outer" in cmd:
            sc = mode["scenario"]
            if sc == "timeout_confirmed":
                return BoundedSubprocessResult(124, "partial\n", "", 1000, timed_out=True)
            if sc == "cancel_confirmed":
                return BoundedSubprocessResult(143, "", "", 500, cancelled=True)
            if sc == "cleanup_mismatch":
                return BoundedSubprocessResult(124, "", "", 1000, timed_out=True)
            if sc == "cleanup_timed_out":
                return BoundedSubprocessResult(124, "", "", 1000, timed_out=True)
            if sc == "host_exc_unconfirmed":
                raise RuntimeError("boom-exec")
            raise AssertionError(f"Unknown scenario: {sc}")
        if cmd[1] == "exec" and "fc-exec-cleanup" in cmd:
            # Cleanup must NEVER inherit an already-set stop_event
            assert kwargs.get("stop_event") is None
            assert _extract_flag_values(cmd, "-u") == ["1000:1000"]
            sc = mode["scenario"]
            if sc in {"timeout_confirmed", "cancel_confirmed"}:
                return BoundedSubprocessResult(0, "FC_CLEANUP_OK: confirmed_absent\n", "", 5)
            if sc == "cleanup_mismatch":
                return BoundedSubprocessResult(
                    3, "FC_CLEANUP_MISMATCH: leader pid=99 changed\n", "", 5
                )
            if sc == "cleanup_timed_out":
                return BoundedSubprocessResult(124, "", "", 15000, timed_out=True)
            if sc == "host_exc_unconfirmed":
                return BoundedSubprocessResult(
                    4, "FC_CLEANUP_UNCONFIRMED: processes still alive in pgid=99\n", "", 5
                )
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", fake_run)

    sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_scratch_root=scratch_root,
        verify_executor=executor,
    )
    wt, _ = sb.prepare_worktree("FEAT-068", "fc/FEAT-068-cancel", "main")
    try:
        # 1. Timeout + confirmed cleanup -> no unconfirmed warning, matching nonce passed
        calls.clear()
        mode["scenario"] = "timeout_confirmed"
        res_to = sb.run_verify(wt, "sleep 60", timeout_sec=5)
        assert not res_to.succeeded
        assert res_to.exit_code == 124
        assert "cleanup unconfirmed" not in res_to.stderr.lower()
        outer_cmd = [c for c in calls if "fc-exec-outer" in c][0]
        cleanup_cmd = [c for c in calls if "fc-exec-cleanup" in c][0]
        outer_nonce = outer_cmd[outer_cmd.index("fc-exec-outer") + 1]
        cleanup_nonce = cleanup_cmd[cleanup_cmd.index("fc-exec-cleanup") + 1]
        assert cleanup_nonce == outer_nonce
        expected_marker = f"/tmp/fc-exec-{outer_nonce}"
        assert cleanup_cmd[cleanup_cmd.index("fc-exec-cleanup") + 2] == expected_marker

        # 2. Cancellation + confirmed cleanup (with stop_event set)
        calls.clear()
        mode["scenario"] = "cancel_confirmed"
        stop_ev = threading.Event()
        res_cancel = sb.run_verify(wt, "sleep 60", stop_event=stop_ev)
        assert not res_cancel.succeeded
        assert res_cancel.exit_code == 143
        assert "cleanup unconfirmed" not in res_cancel.stderr.lower()
        assert any("fc-exec-cleanup" in c for c in calls)

        # 3. PID-reuse mismatch during cleanup fails loudly in stderr and warning log
        calls.clear()
        caplog.clear()
        mode["scenario"] = "cleanup_mismatch"
        with caplog.at_level(logging.WARNING, logger="forgecruise.verify_executors"):
            res_mm = sb.run_verify(wt, "sleep 60", timeout_sec=5)
        assert not res_mm.succeeded
        assert "cleanup unconfirmed" in res_mm.stderr.lower()
        assert "fc_cleanup_mismatch" in res_mm.stderr.lower()
        assert any("cleanup unconfirmed" in rec.message.lower() for rec in caplog.records)

        # 4. Cleanup timeout fails loudly
        calls.clear()
        caplog.clear()
        mode["scenario"] = "cleanup_timed_out"
        with caplog.at_level(logging.WARNING, logger="forgecruise.verify_executors"):
            res_cto = sb.run_verify(wt, "sleep 60", timeout_sec=5)
        assert not res_cto.succeeded
        assert "cleanup unconfirmed" in res_cto.stderr.lower()
        assert "timed out" in res_cto.stderr.lower()

        # 5. Unexpected host exception + unconfirmed cleanup raises WorkspaceError loudly
        calls.clear()
        mode["scenario"] = "host_exc_unconfirmed"
        with pytest.raises(WorkspaceError, match="cleanup unconfirmed"):
            sb.run_verify(wt, "pytest -q")
    finally:
        sb.cleanup_worktree(wt)


def _read_proc_stat(pid: int) -> tuple[str, int, int, int] | None:
    """Return `(state, ppid, pgid, starttime)` parsed from `/proc/<pid>/stat`, or None."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    idx = raw.rfind(") ")
    if idx == -1:
        return None
    fields = raw[idx + 2 :].split()
    if len(fields) < 20:
        return None
    return fields[0], int(fields[1]), int(fields[2]), int(fields[19])


def _live_pids_in_pgid(pgid: int) -> list[int]:
    """Return all live (non-zombie) PIDs currently belonging to process group `pgid`."""
    live: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        parsed = _read_proc_stat(pid)
        if parsed is None:
            continue
        state, _ppid, proc_pgid, _starttime = parsed
        if proc_pgid == pgid and state != "Z":
            live.append(pid)
    return live


def test_posix_in_container_wrapper_real_term_kill_escalation_and_pid_reuse_guard(
    tmp_path: Path,
) -> None:
    """Exercise the real POSIX wrapper & cleanup script on Linux: TERM->KILL & PID-reuse guard."""
    nonce = secrets.token_hex(12)
    marker_dir = tmp_path / f"fc-exec-{nonce}"
    env = dict(os.environ)
    env["FORGECRUISE_EXEC_NONCE"] = nonce

    # 1. Spawn a real process group that traps SIGTERM so cleanup MUST escalate TERM -> KILL
    verify_cmd = 'trap "" TERM; sleep 60 & wait'
    proc = subprocess.Popen(
        [
            "/bin/sh",
            "-c",
            _DOCKER_EXEC_OUTER_SCRIPT,
            "fc-exec-outer",
            nonce,
            str(marker_dir),
            _DOCKER_EXEC_INNER_SCRIPT,
            _DOCKER_EXEC_PY_SETSID,
            "/bin/sh",
            "-c",
            verify_cmd,
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        marker_file = marker_dir / "pgid"
        deadline = time.monotonic() + 5.0
        while not marker_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker_file.is_file(), "Wrapper failed to write private pgid marker"
        assert stat.S_IMODE(marker_dir.stat().st_mode) == 0o700
        parts = marker_file.read_text(encoding="utf-8").strip().split(":")
        assert len(parts) == 3
        recorded_pgid = int(parts[0])
        recorded_start = int(parts[1])
        assert recorded_pgid > 1
        assert parts[2] == nonce

        # Recorded start_marker MUST equal the real kernel starttime (not `<ppid>0`)
        leader_stat = _read_proc_stat(recorded_pgid)
        assert leader_stat is not None
        _state, leader_ppid, leader_pgid, leader_starttime = leader_stat
        assert leader_pgid == recorded_pgid
        assert recorded_start == leader_starttime
        assert str(recorded_start) != f"{leader_ppid}0"

        # Confirm live non-zombie process group exists before cleanup
        assert recorded_pgid in _live_pids_in_pgid(recorded_pgid)

        # Invoke real cleanup script (short grace_steps=2 so TERM escalates quickly to KILL)
        cleanup_env = {k: v for k, v in os.environ.items() if k != "FORGECRUISE_EXEC_NONCE"}
        cleanup_res = subprocess.run(
            [
                "/bin/sh",
                "-c",
                _DOCKER_EXEC_CLEANUP_SCRIPT,
                "fc-exec-cleanup",
                nonce,
                str(marker_dir),
                "2",
            ],
            env=cleanup_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert cleanup_res.returncode == 0, (
            f"stdout={cleanup_res.stdout}\nstderr={cleanup_res.stderr}"
        )
        assert "FC_CLEANUP_OK" in cleanup_res.stdout
        assert not marker_dir.exists()
        proc.wait(timeout=5)
        # Check /proc for zero non-zombie processes (does not rely on immediate PID 1 reaping)
        assert _live_pids_in_pgid(recorded_pgid) == []
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        shutil.rmtree(marker_dir, ignore_errors=True)

    # 2. Reparented leader regression: killing fc-exec-outer changes leader ppid without changing
    #    real kernel starttime; cleanup must still match and terminate the runaway process group.
    rep_nonce = secrets.token_hex(12)
    rep_marker_dir = tmp_path / f"fc-exec-{rep_nonce}"
    rep_env = dict(os.environ)
    rep_env["FORGECRUISE_EXEC_NONCE"] = rep_nonce
    rep_proc = subprocess.Popen(
        [
            "/bin/sh",
            "-c",
            _DOCKER_EXEC_OUTER_SCRIPT,
            "fc-exec-outer",
            rep_nonce,
            str(rep_marker_dir),
            _DOCKER_EXEC_INNER_SCRIPT,
            _DOCKER_EXEC_PY_SETSID,
            "/bin/sh",
            "-c",
            'trap "" TERM; sleep 60 & wait',
        ],
        env=rep_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    rep_pgid: int | None = None
    try:
        rep_marker_file = rep_marker_dir / "pgid"
        deadline = time.monotonic() + 5.0
        while not rep_marker_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert rep_marker_file.is_file()
        rep_parts = rep_marker_file.read_text(encoding="utf-8").strip().split(":")
        rep_pgid = int(rep_parts[0])
        rep_start = int(rep_parts[1])

        # Kill outer shell so leader is reparented (ppid changes!)
        rep_proc.kill()
        rep_proc.wait(timeout=5)
        reparented_stat = _read_proc_stat(rep_pgid)
        assert reparented_stat is not None
        assert reparented_stat[1] != rep_proc.pid
        assert reparented_stat[3] == rep_start

        cleanup_env = {k: v for k, v in os.environ.items() if k != "FORGECRUISE_EXEC_NONCE"}
        rep_cleanup = subprocess.run(
            [
                "/bin/sh",
                "-c",
                _DOCKER_EXEC_CLEANUP_SCRIPT,
                "fc-exec-cleanup",
                rep_nonce,
                str(rep_marker_dir),
                "2",
            ],
            env=cleanup_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert rep_cleanup.returncode == 0, (
            f"stdout={rep_cleanup.stdout}\nstderr={rep_cleanup.stderr}"
        )
        assert "FC_CLEANUP_OK" in rep_cleanup.stdout
        assert not rep_marker_dir.exists()
        assert _live_pids_in_pgid(rep_pgid) == []
    finally:
        if rep_proc.poll() is None:
            rep_proc.kill()
            rep_proc.wait(timeout=5)
        if rep_pgid is not None and _live_pids_in_pgid(rep_pgid):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(rep_pgid, signal.SIGKILL)
        shutil.rmtree(rep_marker_dir, ignore_errors=True)

    # 3. PID-reuse guard: innocent process (even with same ppid and `<ppid>0` marker) is NEVER
    #    killed because real kernel starttime differs!
    innocent = subprocess.Popen(
        ["/bin/sh", "-c", "sleep 30"],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    bad_nonce = secrets.token_hex(12)
    bad_marker_dir = tmp_path / f"fc-exec-{bad_nonce}"
    try:
        innocent_stat = _read_proc_stat(innocent.pid)
        assert innocent_stat is not None
        innocent_ppid = innocent_stat[1]
        bad_marker_dir.mkdir(mode=0o700)
        # Write innocent's real pgid with `<ppid>0` as start_marker (regression for unbraced $20)
        (bad_marker_dir / "pgid").write_text(
            f"{innocent.pid}:{innocent_ppid}0:{bad_nonce}\n", encoding="utf-8"
        )
        cleanup_env = {k: v for k, v in os.environ.items() if k != "FORGECRUISE_EXEC_NONCE"}
        guard_res = subprocess.run(
            [
                "/bin/sh",
                "-c",
                _DOCKER_EXEC_CLEANUP_SCRIPT,
                "fc-exec-cleanup",
                bad_nonce,
                str(bad_marker_dir),
                "2",
            ],
            env=cleanup_env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert guard_res.returncode == 3
        assert "FC_CLEANUP_MISMATCH" in guard_res.stdout
        # Innocent process MUST still be alive!
        assert innocent.poll() is None
    finally:
        with pytest.raises(ProcessLookupError) if innocent.poll() is not None else _null_ctx():
            os.killpg(innocent.pid, signal.SIGKILL)
        innocent.wait(timeout=5)
        shutil.rmtree(bad_marker_dir, ignore_errors=True)


class _null_ctx:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_args: Any) -> None:
        return None


def test_docker_exec_sandbox_dirty_non_git_retry_and_tamper_detection(
    temp_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject dirty/non-Git dirs, preserve transient retries, and catch tracked tampering."""
    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b: "/usr/bin/docker"
    )
    mapped_root = tmp_path / "mapped-sb"
    scratch_root = mapped_root / "scratch"
    mapped_root.mkdir()

    cfg = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_EXEC,
        container="dev-box",
        mount_mappings=[
            ContainerMountMapping(host_prefix=str(mapped_root), container_prefix="/ws")
        ],
    )
    executor = DockerExecVerifyExecutor(cfg)
    sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_scratch_root=scratch_root,
        verify_executor=executor,
        verify_transient_retries=1,
        verify_retry_backoff_sec=0.0,
    )

    # 1. Non-Git directory fails closed
    non_git = mapped_root / "plain-dir"
    non_git.mkdir()
    with pytest.raises(WorkspaceError, match="non-Git directory"):
        sb.run_verify(non_git, "true")

    wt, _ = sb.prepare_worktree("FEAT-068", "fc/FEAT-068-sandbox", "main")
    try:
        # 2. Dirty worktree fails closed before invoking Docker
        (wt / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        with pytest.raises(WorkspaceError, match="clean committed Git checkout"):
            sb.run_verify(wt, "true")

        _git(wt, "add", "dirty.txt")
        _git(wt, "commit", "-m", "commit dirty")

        from forgecruise.workspace import run_subprocess_bounded as real_run

        inspect_json = _inspect_payload(
            mounts=[{"Type": "bind", "Source": str(mapped_root), "Destination": "/ws", "RW": True}]
        )

        # 3. Transient retry succeeds on second attempt & scratch checkout torn down
        attempts = {"n": 0}

        def fake_retry(cmd: list[str], **kwargs: Any) -> BoundedSubprocessResult:
            if cmd[0] != "/usr/bin/docker":
                return real_run(cmd, **kwargs)
            if cmd[1] == "inspect":
                return BoundedSubprocessResult(0, inspect_json + "\n", "", 2)
            attempts["n"] += 1
            if attempts["n"] == 1:
                return BoundedSubprocessResult(
                    1,
                    "",
                    "npm error network ECONNRESET request to https://registry.npmjs.org/x failed",
                    5,
                )
            return BoundedSubprocessResult(0, "ok-after-retry\n", "", 5)

        monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", fake_retry)
        res_retry = sb.run_verify(wt, "npm test")
        assert res_retry.succeeded
        assert attempts["n"] == 2
        assert list(scratch_root.iterdir()) == []

        # 4. Tracked file tampering inside container caught by host `_verify_checkout`
        def fake_tamper(cmd: list[str], **kwargs: Any) -> BoundedSubprocessResult:
            if cmd[0] != "/usr/bin/docker":
                return real_run(cmd, **kwargs)
            if cmd[1] == "inspect":
                return BoundedSubprocessResult(0, inspect_json + "\n", "", 2)
            checkout_dir = Path(kwargs["cwd"])
            (checkout_dir / "dirty.txt").write_text("tampered-in-container\n", encoding="utf-8")
            return BoundedSubprocessResult(0, "ok\n", "", 5)

        monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", fake_tamper)
        res_tamper = sb.run_verify(wt, "pytest -q")
        assert not res_tamper.succeeded
        assert "changed HEAD, index or tracked files" in res_tamper.stderr
        assert (wt / "dirty.txt").read_text(encoding="utf-8") == "dirty\n"
    finally:
        sb.cleanup_worktree(wt)


def _pick_local_live_docker_image(docker_bin: str) -> str | None:
    """Return an already-present local POSIX image (never pulling) for live-Docker smoke testing."""
    for candidate in ("python:3.12-slim", "alpine:latest", "ubuntu:24.04", "ubuntu:22.04"):
        image_id, _err, _cancelled = inspect_docker_image_id(docker_bin, candidate)
        if image_id is not None:
            return candidate
    return None


@pytest.mark.real_docker
def test_docker_exec_live_smoke(temp_repo: Path, tmp_path: Path) -> None:
    """End-to-end live-Docker `docker_exec` smoke test (skips cleanly if Docker unavailable)."""
    docker_bin = resolve_docker_bin()
    if docker_bin is None:
        pytest.skip("Docker binary not available on host")
    server_ver, _err = probe_docker_daemon_version(docker_bin)
    if server_ver is None:
        pytest.skip("Docker daemon not reachable on host")
    image = _pick_local_live_docker_image(docker_bin)
    if image is None:
        pytest.skip("No local POSIX base image available (live test never pulls)")

    mapped_root = (tmp_path / "live-exec-root").resolve()
    mapped_root.mkdir()
    scratch_root = mapped_root / "scratch"
    container_name = f"fc-test-exec-{secrets.token_hex(6)}"

    start_proc = subprocess.run(
        [
            docker_bin,
            "run",
            "-d",
            "--rm",
            "--name",
            container_name,
            "-v",
            f"{mapped_root}:/workspace:rw",
            image,
            "sleep",
            "180",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if start_proc.returncode != 0:
        pytest.skip(f"Unable to start temporary dev container: {start_proc.stderr.strip()}")

    try:
        cfg = VerifyExecutorConfig(
            mode=VerifyExecutorMode.DOCKER_EXEC,
            container=container_name,
            mount_mappings=[
                ContainerMountMapping(host_prefix=str(mapped_root), container_prefix="/workspace")
            ],
            shell="/bin/sh",
        )
        executor = DockerExecVerifyExecutor(
            cfg,
            prepend_worktree_pythonpath=True,
            cleanup_grace_steps=3,
        )
        assert executor.allows_same_host_reuse() is False
        assert executor.allows_cross_host_reuse() is False

        sb = GitWorktreeSandbox(
            temp_repo,
            protected_paths=[],
            verify_scratch_root=scratch_root,
            verify_executor=executor,
            prepend_worktree_pythonpath=True,
        )
        wt, _ = sb.prepare_worktree("FEAT-068", "fc/FEAT-068-live", "main")
        try:
            (wt / "hello.txt").write_text("hello-docker-exec\n", encoding="utf-8")
            _git(wt, "add", "hello.txt")
            _git(wt, "commit", "-m", "add hello")

            smoke_cmd = (
                'case "$FORGECRUISE_WORKTREE_DIR" in '
                "/workspace/scratch/*) ;; *) exit 21 ;; esac && "
                'test "$FORGECRUISE_VERIFY_EXECUTOR" = "docker_exec" && '
                'test "$PYTHONPATH" = "$FORGECRUISE_WORKTREE_DIR" && '
                'test "$GIT_CONFIG_GLOBAL" = "/dev/null" && '
                'test "$GIT_CONFIG_NOSYSTEM" = "1" && '
                'test "$FORGECRUISE_SPEC_ID" = "FEAT-068" && '
                'test -z "${FORGECRUISE_REPO_DIR:-}" && '
                'test -z "${FORGECRUISE_STATE_DIR:-}" && '
                "cat hello.txt"
            )
            res = sb.run_verify(
                wt,
                smoke_cmd,
                verify_context=VerifyContext(spec_id="FEAT-068", verify_stage="dispatch"),
                timeout_sec=30,
            )
            assert res.succeeded, f"stderr={res.stderr}\nstdout={res.stdout}"
            assert "hello-docker-exec" in res.stdout
            assert list(scratch_root.iterdir()) == []

            # Supervised in-container cancellation with SIGTERM-ignoring child -> TERM->KILL
            res_timeout = sb.run_verify(
                wt,
                'trap "" TERM; sleep 90 & wait',
                timeout_sec=2,
            )
            assert not res_timeout.succeeded
            assert res_timeout.exit_code == 124
            assert "cleanup unconfirmed" not in res_timeout.stderr.lower()

            # Confirm zero leftover sleep 90 or /tmp/fc-exec-* inside the running container
            check_proc = subprocess.run(
                [
                    docker_bin,
                    "exec",
                    container_name,
                    "/bin/sh",
                    "-c",
                    "ls -d /tmp/fc-exec-* 2>/dev/null || true; "
                    "for d in /proc/[0-9]*; do "
                    '  p="${d#/proc/}"; [ "$p" = "$$" ] && continue; '
                    '  [ -r "$d/cmdline" ] || continue; '
                    '  cmd=$(tr "\\0" " " < "$d/cmdline" 2>/dev/null || true); '
                    '  case "$cmd" in *"sleep 90"*) echo "STRAY:$p:$cmd" ;; esac; '
                    "done",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            assert check_proc.stdout.strip() == "", f"Leftover artifacts: {check_proc.stdout!r}"
        finally:
            sb.cleanup_worktree(wt)
    finally:
        subprocess.run(
            [docker_bin, "rm", "-f", container_name],
            capture_output=True,
            text=True,
            check=False,
        )
