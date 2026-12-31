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
            assert "0123456789abcdef" * 4 in cmd
            assert "dev-box" not in cmd
        if cmd[1] == "exec" and "fc-exec-cleanup" in cmd:
            return BoundedSubprocessResult(0, "FC_CLEANUP_OK: confirmed_absent\n", "", 2)
        if cmd[1] == "exec":
            # `.git` MUST be stashed outside checkout while docker exec runs
            assert not os.path.lexists(checkout / ".git")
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
        if cmd[1] == "exec" and "fc-exec-cleanup" in cmd:
            return BoundedSubprocessResult(0, "FC_CLEANUP_OK: confirmed_absent\n", "", 2)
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
            if cmd[1] == "exec" and "fc-exec-cleanup" in cmd:
                return BoundedSubprocessResult(0, "FC_CLEANUP_OK: confirmed_absent\n", "", 2)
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
            if cmd[1] == "exec" and "fc-exec-cleanup" in cmd:
                return BoundedSubprocessResult(0, "FC_CLEANUP_OK: confirmed_absent\n", "", 2)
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


def test_docker_exec_git_isolation_mount_exclusion_exdev_pin_cleanup_and_tamper(
    temp_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FIX-036: Mount exclusion, EXDEV stash/restore, checkout pin, cleanup, and tamper."""
    import errno as _errno
    import tempfile as _tempfile

    from forgecruise.workspace import run_subprocess_bounded as real_run

    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b: "/usr/bin/docker"
    )
    mapped_root = tmp_path / "mapped-iso"
    mapped_root.mkdir()
    outside_root = tmp_path / "outside-iso"
    outside_root.mkdir()

    cfg = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_EXEC,
        container="dev-box",
        mount_mappings=[
            ContainerMountMapping(host_prefix=str(mapped_root), container_prefix="/ws")
        ],
    )
    executor = DockerExecVerifyExecutor(cfg)
    inspect_json = _inspect_payload(
        mounts=[{"Type": "bind", "Source": str(mapped_root), "Destination": "/ws", "RW": True}]
    )

    # 1. Preflight rejects stash dir overlapping container mounts BEFORE mutating .git
    wt_stash = mapped_root / "wt-stash"
    wt_stash.mkdir()
    orig_ptr = f"gitdir: {outside_root / 'repo' / '.git' / 'worktrees' / 'w1'}\n"
    (wt_stash / ".git").write_text(orig_ptr, encoding="utf-8")

    def _inspect_only(cmd: list[str], **_kwargs: Any) -> BoundedSubprocessResult:
        if cmd[1] == "inspect":
            return BoundedSubprocessResult(0, inspect_json + "\n", "", 2)
        raise AssertionError(f"docker exec must not run when preflight fails: {cmd}")

    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", _inspect_only)
    real_mkdtemp = _tempfile.mkdtemp
    monkeypatch.setattr(
        "forgecruise.verify_executors.tempfile.mkdtemp",
        lambda prefix="": real_mkdtemp(prefix=prefix, dir=str(mapped_root)),
    )
    with pytest.raises(WorkspaceError, match="overlaps"):
        executor.execute(
            VerifyExecutionRequest(
                checkout_path=wt_stash, verify_cmd="true", env={}, timeout_sec=15.0
            )
        )
    assert (wt_stash / ".git").read_text(encoding="utf-8") == orig_ptr
    monkeypatch.setattr("forgecruise.verify_executors.tempfile.mkdtemp", real_mkdtemp)

    # 2. Preflight rejects worktree gitdir and resolved commondir overlapping container mounts
    exposed_common = mapped_root / "exposed-repo" / ".git"
    exposed_wt_gd = exposed_common / "worktrees" / "w2"
    exposed_wt_gd.mkdir(parents=True)
    (exposed_wt_gd / "commondir").write_text("../..\n", encoding="utf-8")
    wt_exposed = mapped_root / "wt-exposed"
    wt_exposed.mkdir()
    (wt_exposed / ".git").write_text(f"gitdir: {exposed_wt_gd}\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="worktree gitdir"):
        executor.execute(
            VerifyExecutionRequest(
                checkout_path=wt_exposed, verify_cmd="true", env={}, timeout_sec=15.0
            )
        )
    assert (wt_exposed / ".git").exists()

    # Worktree gitdir outside mounts, but its commondir points INSIDE mounts -> rejected
    ext_gd = outside_root / "ext-gd"
    ext_gd.mkdir()
    (ext_gd / "commondir").write_text(str(exposed_common) + "\n", encoding="utf-8")
    wt_exposed_common = mapped_root / "wt-exposed-common"
    wt_exposed_common.mkdir()
    (wt_exposed_common / ".git").write_text(f"gitdir: {ext_gd}\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="git-common-dir"):
        executor.execute(
            VerifyExecutionRequest(
                checkout_path=wt_exposed_common, verify_cmd="true", env={}, timeout_sec=15.0
            )
        )
    assert (wt_exposed_common / ".git").exists()

    # 3. Standalone `.git` dir: symlink inside .git rejected; detached + EXDEV-safe
    standalone = mapped_root / "standalone-repo"
    standalone.mkdir()
    (standalone / ".git").mkdir()
    (standalone / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (standalone / ".git" / "evil-link").symlink_to(outside_root)
    with pytest.raises(WorkspaceError, match="symlink"):
        executor.execute(
            VerifyExecutionRequest(
                checkout_path=standalone, verify_cmd="true", env={}, timeout_sec=15.0
            )
        )
    (standalone / ".git" / "evil-link").unlink()

    # Simulate EXDEV on cross-filesystem rename during both stash and restore!
    real_rename = os.rename
    exdev_calls = {"n": 0}

    def _exdev_rename(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        src_p, dst_p = Path(src), Path(dst)
        if src_p.parent != dst_p.parent:
            exdev_calls["n"] += 1
            raise OSError(_errno.EXDEV, "Invalid cross-device link")
        real_rename(src, dst, *args, **kwargs)

    observed_events: list[str] = []

    def _standalone_run(cmd: list[str], **_kwargs: Any) -> BoundedSubprocessResult:
        if cmd[1] == "inspect":
            return BoundedSubprocessResult(0, inspect_json + "\n", "", 2)
        if cmd[1] == "exec" and "fc-exec-outer" in cmd:
            observed_events.append("exec")
            assert not os.path.lexists(standalone / ".git"), ".git must be detached during exec"
            return BoundedSubprocessResult(0, "standalone-ok\n", "", 4)
        if cmd[1] == "exec" and "fc-exec-cleanup" in cmd:
            observed_events.append("cleanup")
            # Cleanup MUST run BEFORE .git is restored!
            assert not os.path.lexists(standalone / ".git")
            return BoundedSubprocessResult(0, "FC_CLEANUP_OK: confirmed_absent\n", "", 2)
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr("forgecruise.verify_executors.os.rename", _exdev_rename)
    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", _standalone_run)
    res_exdev = executor.execute(
        VerifyExecutionRequest(
            checkout_path=standalone, verify_cmd="true", env={}, timeout_sec=15.0
        )
    )
    assert res_exdev.returncode == 0
    assert observed_events == ["exec", "cleanup"]
    assert exdev_calls["n"] >= 2
    assert (standalone / ".git" / "HEAD").read_text(encoding="utf-8") == "ref: refs/heads/main\n"

    # EXDEV staging copy failure must NOT delete original .git
    monkeypatch.setattr(
        "forgecruise.verify_executors._copy_dir_nofollow_verified",
        lambda _s, _d: (_ for _ in ()).throw(WorkspaceError("simulated copy failure")),
    )
    with pytest.raises(WorkspaceError, match="simulated copy failure"):
        executor.execute(
            VerifyExecutionRequest(
                checkout_path=standalone, verify_cmd="true", env={}, timeout_sec=15.0
            )
        )
    assert (standalone / ".git" / "HEAD").read_text(encoding="utf-8") == "ref: refs/heads/main\n"

    # EXDEV partial unlink failure after verified staging MUST preserve the intact stash backup
    # instead of deleting ephemeral_dir in finally: (run-206-dispatch-r0-f2).
    monkeypatch.undo()
    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b: "/usr/bin/docker"
    )
    monkeypatch.setattr("forgecruise.verify_executors.os.rename", _exdev_rename)
    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", _standalone_run)

    partial_standalone = mapped_root / "standalone-partial-unlink"
    partial_standalone.mkdir()
    (partial_standalone / ".git").mkdir()
    (partial_standalone / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (partial_standalone / ".git" / "config").write_text("[core]\n", encoding="utf-8")

    def _partial_remove(path: Path) -> None:
        head = path / "HEAD"
        if head.exists():
            head.unlink()
        raise OSError("simulated partial unlink failure")

    monkeypatch.setattr("forgecruise.verify_executors._remove_entry_nofollow", _partial_remove)
    with pytest.raises(WorkspaceError, match="staging verified .git backup at ") as partial_exc:
        executor.execute(
            VerifyExecutionRequest(
                checkout_path=partial_standalone, verify_cmd="true", env={}, timeout_sec=15.0
            )
        )
    # Original .git was partially deleted, so the preserved stash backup MUST still exist intact!
    assert not (partial_standalone / ".git" / "HEAD").exists()
    err_msg = str(partial_exc.value)
    marker = "staging verified .git backup at "
    preserved_git = Path(err_msg.split(marker, 1)[1].split(": ", 1)[0])
    try:
        assert preserved_git.is_dir()
        assert (preserved_git / "HEAD").read_text(encoding="utf-8") == "ref: refs/heads/main\n"
        assert (preserved_git / "config").read_text(encoding="utf-8") == "[core]\n"
        assert not (preserved_git.parent.parent / "verify.env").exists()
    finally:
        shutil.rmtree(preserved_git.parent.parent, ignore_errors=True)

    monkeypatch.undo()
    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b: "/usr/bin/docker"
    )

    # 4. Container-created `.git` tamper (file/dir/symlink) fails non-retryable & restores .git
    for tamper_kind in ("file", "dir", "symlink"):
        wt_t = mapped_root / f"wt-tamper-{tamper_kind}"
        wt_t.mkdir()
        (wt_t / ".git").write_text(orig_ptr, encoding="utf-8")
        decoy_target = outside_root / f"decoy-{tamper_kind}"
        decoy_target.write_text("do-not-delete\n", encoding="utf-8")

        def _run_tamper(
            cmd: list[str],
            *,
            _kind: str = tamper_kind,
            _wt: Path = wt_t,
            _decoy: Path = decoy_target,
            **_kwargs: Any,
        ) -> BoundedSubprocessResult:
            if cmd[1] == "inspect":
                return BoundedSubprocessResult(0, inspect_json + "\n", "", 2)
            if cmd[1] == "exec" and "fc-exec-outer" in cmd:
                if _kind == "file":
                    (_wt / ".git").write_text("gitdir: /evil\n", encoding="utf-8")
                elif _kind == "dir":
                    (_wt / ".git").mkdir()
                    (_wt / ".git" / "config").write_text("[core]\n", encoding="utf-8")
                else:
                    (_wt / ".git").symlink_to(_decoy)
                return BoundedSubprocessResult(0, "fake-green\n", "", 3)
            if cmd[1] == "exec" and "fc-exec-cleanup" in cmd:
                return BoundedSubprocessResult(0, "FC_CLEANUP_OK: confirmed_absent\n", "", 2)
            raise AssertionError(f"Unexpected cmd: {cmd}")

        monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", _run_tamper)
        res_t = executor.execute(
            VerifyExecutionRequest(checkout_path=wt_t, verify_cmd="true", env={}, timeout_sec=15.0)
        )
        assert res_t.returncode != 0
        assert res_t.non_retryable is True
        assert "container-created .git" in res_t.stderr
        # Original host .git restored and symlink target untouched
        assert (wt_t / ".git").read_text(encoding="utf-8") == orig_ptr
        assert decoy_target.read_text(encoding="utf-8") == "do-not-delete\n"

    # 5. Unconfirmed cleanup preserves stashed .git (does NOT restore) and stops sandbox retries
    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", real_run)

    scratch_root = mapped_root / "scratch-unconfirmed"
    sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_scratch_root=scratch_root,
        verify_executor=executor,
        verify_transient_retries=2,
        verify_retry_backoff_sec=0.0,
    )
    wt_sb, _ = sb.prepare_worktree("FIX-036", "fc/FIX-036-unconfirmed", "main")
    preserved_paths: list[Path] = []
    try:
        outer_calls = {"n": 0}

        def _unconfirmed_retry(cmd: list[str], **kwargs: Any) -> BoundedSubprocessResult:
            if cmd[0] != "/usr/bin/docker":
                return real_run(cmd, **kwargs)
            if cmd[1] == "inspect":
                return BoundedSubprocessResult(0, inspect_json + "\n", "", 2)
            if cmd[1] == "exec" and "fc-exec-outer" in cmd:
                outer_calls["n"] += 1
                return BoundedSubprocessResult(
                    1,
                    "",
                    "npm error network ECONNRESET request to https://registry.npmjs.org/x failed",
                    5,
                )
            if cmd[1] == "exec" and "fc-exec-cleanup" in cmd:
                return BoundedSubprocessResult(
                    5, "FC_CLEANUP_UNCONFIRMED: processes with matching nonce still alive\n", "", 3
                )
            raise AssertionError(f"Unexpected cmd: {cmd}")

        monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", _unconfirmed_retry)
        res_unconf = sb.run_verify(wt_sb, "npm test")
        assert not res_unconf.succeeded
        assert outer_calls["n"] == 1, "Unconfirmed cleanup must stop retries immediately"
        assert "cleanup unconfirmed" in res_unconf.stderr.lower()
        assert "preserved stashed host .git at " in res_unconf.stderr
        # Extract preserved stash path and verify it still exists on host!
        marker = "preserved stashed host .git at "
        idx = res_unconf.stderr.index(marker) + len(marker)
        stash_str = res_unconf.stderr[idx:].split(")", 1)[0].strip()
        stash_p = Path(stash_str)
        preserved_paths.append(stash_p.parent.parent)
        assert stash_p.is_file()
        assert stash_p.read_text(encoding="utf-8").startswith("gitdir:")
    finally:
        sb.cleanup_worktree(wt_sb)
        for p in preserved_paths:
            shutil.rmtree(p, ignore_errors=True)

    # 6. Pinned checkout identity swap preserves stashed .git and fails non-retryable
    wt_pin = mapped_root / "wt-pin"
    wt_pin.mkdir()
    (wt_pin / ".git").write_text(orig_ptr, encoding="utf-8")
    wt_swapped_backup = mapped_root / "wt-pin-orig"

    def _run_swap(cmd: list[str], **_kwargs: Any) -> BoundedSubprocessResult:
        if cmd[1] == "inspect":
            return BoundedSubprocessResult(0, inspect_json + "\n", "", 2)
        if cmd[1] == "exec" and "fc-exec-outer" in cmd:
            os.rename(wt_pin, wt_swapped_backup)
            wt_pin.mkdir()
            return BoundedSubprocessResult(0, "ok\n", "", 3)
        if cmd[1] == "exec" and "fc-exec-cleanup" in cmd:
            return BoundedSubprocessResult(0, "FC_CLEANUP_OK: confirmed_absent\n", "", 2)
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", _run_swap)
    res_swap = executor.execute(
        VerifyExecutionRequest(checkout_path=wt_pin, verify_cmd="true", env={}, timeout_sec=15.0)
    )
    assert res_swap.returncode != 0
    assert res_swap.non_retryable is True
    assert "identity changed" in res_swap.stderr
    assert not os.path.lexists(wt_pin / ".git")
    marker = "preserving host .git at "
    stash_swap = Path(res_swap.stderr.split(marker, 1)[1].rstrip("."))
    try:
        assert stash_swap.is_file()
        assert stash_swap.read_text(encoding="utf-8") == orig_ptr
    finally:
        shutil.rmtree(stash_swap.parent.parent, ignore_errors=True)

    # 7. Restore failure preserves stashed .git and returns non-zero non-retryable failure
    wt_rf = mapped_root / "wt-restore-fail"
    wt_rf.mkdir()
    (wt_rf / ".git").write_text(orig_ptr, encoding="utf-8")

    def _run_ok(cmd: list[str], **_kwargs: Any) -> BoundedSubprocessResult:
        if cmd[1] == "inspect":
            return BoundedSubprocessResult(0, inspect_json + "\n", "", 2)
        if cmd[1] == "exec" and "fc-exec-outer" in cmd:
            return BoundedSubprocessResult(0, "ok\n", "", 3)
        if cmd[1] == "exec" and "fc-exec-cleanup" in cmd:
            return BoundedSubprocessResult(0, "FC_CLEANUP_OK: confirmed_absent\n", "", 2)
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", _run_ok)
    monkeypatch.setattr(
        "forgecruise.verify_executors._restore_git_entry",
        lambda _s, _d, **_kw: (_ for _ in ()).throw(OSError("simulated restore failure")),
    )
    res_rf = executor.execute(
        VerifyExecutionRequest(checkout_path=wt_rf, verify_cmd="true", env={}, timeout_sec=15.0)
    )
    assert res_rf.returncode != 0
    assert res_rf.non_retryable is True
    assert "Failed to restore stashed host .git" in res_rf.stderr
    rf_marker = "preserved at "
    stash_rf = Path(res_rf.stderr.split(rf_marker, 1)[1].split(")", 1)[0])
    try:
        assert stash_rf.is_file()
        assert stash_rf.read_text(encoding="utf-8") == orig_ptr
    finally:
        shutil.rmtree(stash_rf.parent.parent, ignore_errors=True)


def test_docker_exec_cleanup_nonce_sweep_across_all_marker_branches(
    tmp_path: Path,
) -> None:
    """FIX-036: Individual-PID nonce sweep runs on valid, absent, and mismatched marker branches."""
    cleanup_env = {k: v for k, v in os.environ.items() if k != "FORGECRUISE_EXEC_NONCE"}

    # 1. Valid marker branch: kills PGID AND sweeps detached `setsid` grandchild with same nonce,
    #    while keeping innocent process alive.
    valid_nonce = secrets.token_hex(12)
    valid_marker_dir = tmp_path / f"fc-valid-{valid_nonce}"
    detached_pid_file = tmp_path / "detached.pid"
    valid_env = dict(
        os.environ,
        FORGECRUISE_EXEC_NONCE=valid_nonce,
        FC_DETACHED_PID_FILE=str(detached_pid_file),
    )
    innocent = subprocess.Popen(
        ["/bin/sh", "-c", "sleep 60"],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    valid_proc = subprocess.Popen(
        [
            "/bin/sh",
            "-c",
            _DOCKER_EXEC_OUTER_SCRIPT,
            "fc-exec-outer",
            valid_nonce,
            str(valid_marker_dir),
            _DOCKER_EXEC_INNER_SCRIPT,
            _DOCKER_EXEC_PY_SETSID,
            "/bin/sh",
            "-c",
            (
                "python3 -c 'import os, subprocess; "
                'p = subprocess.Popen(["sleep", "60"], start_new_session=True); '
                'open(os.environ["FC_DETACHED_PID_FILE"], "w").write(str(p.pid))\'; '
                "sleep 60"
            ),
        ],
        env=valid_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    detached_pid: int | None = None
    try:
        deadline = time.monotonic() + 5.0
        while (
            not (valid_marker_dir / "pgid").exists() or not detached_pid_file.exists()
        ) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (valid_marker_dir / "pgid").is_file()
        assert detached_pid_file.is_file()
        detached_pid = int(detached_pid_file.read_text(encoding="utf-8").strip())
        assert _read_proc_stat(detached_pid) is not None

        res_valid = subprocess.run(
            [
                "/bin/sh",
                "-c",
                _DOCKER_EXEC_CLEANUP_SCRIPT,
                "fc-exec-cleanup",
                valid_nonce,
                str(valid_marker_dir),
                "3",
            ],
            env=cleanup_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert res_valid.returncode == 0, f"stdout={res_valid.stdout}\nstderr={res_valid.stderr}"
        assert "FC_CLEANUP_OK" in res_valid.stdout
        assert not valid_marker_dir.exists()
        valid_proc.wait(timeout=5)
        # Detached setsid grandchild MUST be dead (or zombie awaiting parent reap)
        det_st = _read_proc_stat(detached_pid)
        assert det_st is None or det_st[0] == "Z"
        assert innocent.poll() is None
    finally:
        if valid_proc.poll() is None:
            valid_proc.kill()
            valid_proc.wait(timeout=5)
        if detached_pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(detached_pid, signal.SIGKILL)
        shutil.rmtree(valid_marker_dir, ignore_errors=True)

    # 2. Absent marker branch: kills ONLY individual matching-nonce PID, never sibling in PGID!
    absent_nonce = secrets.token_hex(12)
    absent_marker_dir = tmp_path / f"fc-absent-{absent_nonce}"
    sibling_pid_file = tmp_path / "sibling-innocent.pid"
    stray_pid_file = tmp_path / "sibling-stray.pid"
    shared_leader = subprocess.Popen(
        [
            "/bin/sh",
            "-c",
            (
                f"env -u FORGECRUISE_EXEC_NONCE sleep 60 & echo $! > {str(sibling_pid_file)!r}; "
                f"FORGECRUISE_EXEC_NONCE={absent_nonce} sleep 60 & "
                f"echo $! > {str(stray_pid_file)!r}; "
                "wait"
            ),
        ],
        start_new_session=True,
        env=cleanup_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    sibling_pid: int | None = None
    stray_pid: int | None = None
    try:
        deadline = time.monotonic() + 5.0
        while (
            not sibling_pid_file.exists() or not stray_pid_file.exists()
        ) and time.monotonic() < deadline:
            time.sleep(0.05)
        sibling_pid = int(sibling_pid_file.read_text(encoding="utf-8").strip())
        stray_pid = int(stray_pid_file.read_text(encoding="utf-8").strip())
        # Confirm both live in the SAME PGID!
        sib_st = _read_proc_stat(sibling_pid)
        str_st = _read_proc_stat(stray_pid)
        assert sib_st is not None and str_st is not None
        assert sib_st[2] == str_st[2]

        res_absent = subprocess.run(
            [
                "/bin/sh",
                "-c",
                _DOCKER_EXEC_CLEANUP_SCRIPT,
                "fc-exec-cleanup",
                absent_nonce,
                str(absent_marker_dir),
                "3",
            ],
            env=cleanup_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert res_absent.returncode == 5, f"stdout={res_absent.stdout}\nstderr={res_absent.stderr}"
        assert "FC_CLEANUP_UNCONFIRMED" in res_absent.stdout
        assert "FC_CLEANUP_OK" not in res_absent.stdout
        # Matching-nonce stray is dead; innocent sibling in the SAME PGID is still alive!
        str_after = _read_proc_stat(stray_pid)
        assert str_after is None or str_after[0] == "Z"
        sib_after = _read_proc_stat(sibling_pid)
        assert sib_after is not None and sib_after[0] != "Z"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(shared_leader.pid, signal.SIGKILL)
        shared_leader.wait(timeout=5)

    # 3. Mismatched marker branch: sweeps matching-nonce stray PID, removes marker_dir,
    #    keeps innocent process alive, and preserves exit code 3 (`FC_CLEANUP_MISMATCH`).
    mm_nonce = secrets.token_hex(12)
    mm_marker_dir = tmp_path / f"fc-mm-{mm_nonce}"
    mm_marker_dir.mkdir(mode=0o700)
    (mm_marker_dir / "pgid").write_text(f"{innocent.pid}:1:{mm_nonce}\n", encoding="utf-8")
    mm_stray = subprocess.Popen(
        ["/bin/sh", "-c", "sleep 60"],
        start_new_session=True,
        env=dict(os.environ, FORGECRUISE_EXEC_NONCE=mm_nonce),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert _read_proc_stat(mm_stray.pid) is not None
        res_mm = subprocess.run(
            [
                "/bin/sh",
                "-c",
                _DOCKER_EXEC_CLEANUP_SCRIPT,
                "fc-exec-cleanup",
                mm_nonce,
                str(mm_marker_dir),
                "3",
            ],
            env=cleanup_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert res_mm.returncode == 3, f"stdout={res_mm.stdout}\nstderr={res_mm.stderr}"
        assert "FC_CLEANUP_MISMATCH" in res_mm.stdout
        assert not mm_marker_dir.exists()
        # Stray process carrying mm_nonce was killed; innocent process untouched!
        mm_stray.wait(timeout=5)
        assert mm_stray.poll() is not None
        assert innocent.poll() is None
    finally:
        if mm_stray.poll() is None:
            mm_stray.kill()
            mm_stray.wait(timeout=5)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(innocent.pid, signal.SIGKILL)
        innocent.wait(timeout=5)
        shutil.rmtree(mm_marker_dir, ignore_errors=True)


def test_docker_exec_changed_files_manifest_mapped_staging_cleanup_and_zero_reuse(
    temp_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FEAT-076: Stage manifest under verified `verify_scratch_root`, cleanup, keep zero reuse."""
    from forgecruise.workspace import run_subprocess_bounded as real_run

    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b=None: "/usr/bin/docker"
    )
    mapped_root = tmp_path / "exec-mapped"
    scratch_root = mapped_root / "scratch"
    mapped_root.mkdir()
    unmapped_scratch = tmp_path / "unmapped-scratch"
    unmapped_scratch.mkdir()

    cfg = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_EXEC,
        container="dev-box",
        mount_mappings=[
            ContainerMountMapping(host_prefix=str(mapped_root), container_prefix="/ws")
        ],
        user="1000:1000",
    )
    executor = DockerExecVerifyExecutor(cfg)
    assert executor.allows_same_host_reuse() is False
    assert executor.allows_cross_host_reuse() is False
    assert executor.runtime_identity() is None

    inspect_json = _inspect_payload(
        mounts=[{"Type": "bind", "Source": str(mapped_root), "Destination": "/ws", "RW": True}]
    )

    observed: list[dict[str, Any]] = []
    fail_exec = {"flag": False}

    def _fake_docker(cmd: list[str], **kwargs: Any) -> BoundedSubprocessResult:
        if cmd[0] != "/usr/bin/docker":
            return real_run(cmd, **kwargs)
        if cmd[1] == "inspect":
            return BoundedSubprocessResult(0, inspect_json + "\n", "", 2)
        if cmd[1] == "exec" and "fc-exec-cleanup" in cmd:
            return BoundedSubprocessResult(0, "FC_CLEANUP_OK: confirmed_absent\n", "", 2)
        if cmd[1] == "exec" and "fc-exec-outer" in cmd:
            env_file = Path(_extract_flag_values(cmd, "--env-file")[0])
            cenv = _parse_env_file(env_file)
            ctr_manifest = cenv.get("FORGECRUISE_CHANGED_FILES_FILE")
            assert ctr_manifest is not None
            assert ctr_manifest.startswith("/ws/scratch/fc-meta-")
            assert ctr_manifest.endswith("/changed-files.json")
            rel = ctr_manifest.removeprefix("/ws/")
            host_staged = mapped_root / rel
            assert host_staged.is_file()
            assert stat.S_IMODE(host_staged.stat().st_mode) == 0o444
            assert stat.S_IMODE(host_staged.parent.stat().st_mode) == 0o755
            observed.append(
                {
                    "container_path": ctr_manifest,
                    "host_staged": host_staged,
                    "stage_dir": host_staged.parent,
                    "payload": json.loads(host_staged.read_text(encoding="utf-8")),
                }
            )
            if fail_exec["flag"]:
                return BoundedSubprocessResult(2, "", "verify failed\n", 5)
            return BoundedSubprocessResult(0, "exec-manifest-ok\n", "", 5)
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", _fake_docker)

    # 1. End-to-end GitWorktreeSandbox + DockerExecVerifyExecutor delivers real host manifest
    sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_scratch_root=scratch_root,
        verify_executor=executor,
    )
    wt, base_sha = sb.prepare_worktree("FEAT-076-DE", "fc/FEAT-076-de", "main")
    try:
        (wt / "app" / "de_mod.py").write_text("DE = 1\n", encoding="utf-8")
        head_sha = sb.commit_all(wt, "feat: de mod")

        res_ok = sb.run_verify(
            wt,
            "true",
            verify_context=VerifyContext(
                target_branch="main",
                base_sha=base_sha,
                target_sha=base_sha,
                head_sha=head_sha,
                verify_stage="converge",
            ),
        )
        assert res_ok.succeeded, res_ok.stderr
        assert len(observed) == 1
        rec = observed[0]
        assert rec["payload"]["schema_version"] == 1
        assert rec["payload"]["complete"] is True
        assert rec["payload"]["verify_stage"] == "converge"
        assert rec["payload"]["source_changes"] == [
            {"path": "app/de_mod.py", "change_kind": "added"}
        ]
        assert rec["payload"]["target_drift"] == []
        assert rec["payload"]["tested_tree_diff"] == [
            {"path": "app/de_mod.py", "change_kind": "added"}
        ]
        # Staged sibling manifest dir removed unconditionally in finally:
        assert not rec["host_staged"].exists()
        assert not rec["stage_dir"].exists()
        assert list(scratch_root.iterdir()) == []

        # 2. Cleanup also runs when verify_cmd fails
        observed.clear()
        fail_exec["flag"] = True
        res_fail = sb.run_verify(
            wt,
            "false",
            verify_context=VerifyContext(
                target_branch="main",
                base_sha=base_sha,
                target_sha=base_sha,
                head_sha=head_sha,
            ),
        )
        assert not res_fail.succeeded
        assert len(observed) == 1
        assert not observed[0]["stage_dir"].exists()
        assert list(scratch_root.iterdir()) == []
        fail_exec["flag"] = False

        # 3. Unmapped verify_scratch_root & symlinked manifest fail closed before docker exec
        direct_checkout = mapped_root / "direct-wt"
        direct_checkout.mkdir()
        (direct_checkout / ".git").write_text(
            "gitdir: /host/outside/.git/worktrees/d\n", encoding="utf-8"
        )
        raw_manifest = tmp_path / "raw-manifest.json"
        raw_manifest.write_text('{"schema_version": 1, "complete": false}\n', encoding="utf-8")

        with pytest.raises(WorkspaceError, match="mount_mappings"):
            executor.execute(
                VerifyExecutionRequest(
                    checkout_path=direct_checkout,
                    verify_cmd="true",
                    env={},
                    timeout_sec=30.0,
                    changed_files_manifest=raw_manifest,
                    verify_scratch_root=unmapped_scratch,
                )
            )

        sym_manifest = tmp_path / "sym-exec-manifest.json"
        sym_manifest.symlink_to(raw_manifest)
        with pytest.raises(WorkspaceError, match="symlinked changed-files manifest"):
            executor.execute(
                VerifyExecutionRequest(
                    checkout_path=direct_checkout,
                    verify_cmd="true",
                    env={},
                    timeout_sec=30.0,
                    changed_files_manifest=sym_manifest,
                    verify_scratch_root=scratch_root,
                )
            )
    finally:
        sb.cleanup_worktree(wt)


def test_docker_exec_forwards_idle_timeout_and_preserves_timeout_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FEAT-073: DockerExecVerifyExecutor forwards idle_timeout_sec and preserves timeout_reason."""
    mapped_root = tmp_path / "mapped"
    mapped_root.mkdir()
    wt = mapped_root / "wt-idle"
    wt.mkdir()
    (wt / ".git").write_text("gitdir: /tmp/fake-gitdir\n", encoding="utf-8")
    cfg = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_EXEC,
        container="dev-box",
        mount_mappings=[
            ContainerMountMapping(host_prefix=str(mapped_root), container_prefix="/workspace")
        ],
    )
    executor = DockerExecVerifyExecutor(cfg)
    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b: "/usr/bin/docker"
    )
    inspect_json = json.dumps(
        {
            "Id": "a" * 64,
            "State": {"Running": True, "Paused": False, "Restarting": False, "Status": "running"},
            "Mounts": [
                {
                    "Type": "bind",
                    "Source": str(mapped_root),
                    "Destination": "/workspace",
                    "RW": True,
                }
            ],
        }
    )
    calls: list[tuple[bool, float | None]] = []
    cleanup_ok = {"val": True}

    def fake_bounded(cmd: list[str], **kwargs: Any) -> BoundedSubprocessResult:
        is_main = cmd[1] == "exec" and "fc-exec-outer" in cmd
        calls.append((is_main, kwargs.get("idle_timeout_sec")))
        if cmd[1] == "inspect":
            return BoundedSubprocessResult(0, inspect_json + "\n", "", 2)
        if is_main:
            return BoundedSubprocessResult(
                124, "hung\n", "", 2000, timed_out=True, timeout_reason="idle"
            )
        if cmd[1] == "exec" and "fc-exec-cleanup" in cmd:
            if cleanup_ok["val"]:
                return BoundedSubprocessResult(0, "FC_CLEANUP_OK: confirmed_absent\n", "", 2)
            return BoundedSubprocessResult(4, "FC_CLEANUP_UNCONFIRMED: alive\n", "", 2)
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", fake_bounded)

    # 1. Confirmed cleanup preserves timeout_reason='idle' and only passes idle to main exec
    res_clean = executor.execute(
        VerifyExecutionRequest(
            checkout_path=wt,
            verify_cmd="pytest -q",
            env={},
            timeout_sec=120.0,
            idle_timeout_sec=60.0,
        )
    )
    assert res_clean.timed_out is True
    assert res_clean.timeout_reason == "idle"
    assert any(is_main and idle == 60.0 for is_main, idle in calls)
    assert all(idle is None for is_main, idle in calls if not is_main)

    # 2. Unconfirmed cleanup diagnostics also preserve timeout_reason='idle'
    cleanup_ok["val"] = False
    res_diag = executor.execute(
        VerifyExecutionRequest(
            checkout_path=wt,
            verify_cmd="pytest -q",
            env={},
            timeout_sec=120.0,
            idle_timeout_sec=60.0,
        )
    )
    assert res_diag.timed_out is True
    assert res_diag.timeout_reason == "idle"
    assert res_diag.non_retryable is True
    stash_marker = "preserved stashed host .git at "
    if stash_marker in res_diag.stderr:
        stash_path = Path(res_diag.stderr.split(stash_marker, 1)[1].split(")", 1)[0])
        shutil.rmtree(stash_path.parent.parent, ignore_errors=True)


def test_docker_exec_exports_verify_slot_id_strips_spoofed_env_and_keeps_zero_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FEAT-089: Export FORGECRUISE_VERIFY_SLOT_ID, strip spoofed host env, preserve zero reuse."""
    mapped_host = tmp_path / "mapped"
    checkout = mapped_host / "wt"
    checkout.mkdir(parents=True)
    (checkout / ".git").write_text("gitdir: /host/repo/.git/worktrees/s\n", encoding="utf-8")

    inspect_json = _inspect_payload(
        mounts=[{"Type": "bind", "Source": str(mapped_host), "Destination": "/ws", "RW": True}]
    )
    captured_envs: list[dict[str, str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> BoundedSubprocessResult:
        if cmd[1] == "inspect":
            return BoundedSubprocessResult(0, inspect_json + "\n", "", 2)
        if cmd[1] == "exec" and "fc-exec-cleanup" in cmd:
            return BoundedSubprocessResult(0, "FC_CLEANUP_OK: confirmed_absent\n", "", 2)
        if cmd[1] == "exec":
            env_file = Path(_extract_flag_values(cmd, "--env-file")[0])
            captured_envs.append(_parse_env_file(env_file))
            return BoundedSubprocessResult(0, "ok\n", "", 3)
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b: "/usr/bin/docker"
    )
    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", fake_run)

    cfg = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_EXEC,
        container="dev-box",
        mount_mappings=[
            ContainerMountMapping(host_prefix=str(mapped_host), container_prefix="/ws")
        ],
    )
    executor = DockerExecVerifyExecutor(cfg)
    assert executor.runtime_identity() is None
    assert executor.allows_same_host_reuse() is False
    assert executor.allows_cross_host_reuse() is False

    # 1. Exports verify_slot_id and overrides any spoofed host value
    res_set = executor.execute(
        VerifyExecutionRequest(
            checkout_path=checkout,
            verify_cmd="true",
            env={"FORGECRUISE_VERIFY_SLOT_ID": "888"},
            timeout_sec=30.0,
            verify_slot_id=3,
        )
    )
    assert res_set.returncode == 0
    assert captured_envs[-1]["FORGECRUISE_VERIFY_SLOT_ID"] == "3"

    # 2. Strips spoofed host value when verify_slot_id is None
    res_unset = executor.execute(
        VerifyExecutionRequest(
            checkout_path=checkout,
            verify_cmd="true",
            env={"FORGECRUISE_VERIFY_SLOT_ID": "888"},
            timeout_sec=30.0,
            verify_slot_id=None,
        )
    )
    assert res_unset.returncode == 0
    assert "FORGECRUISE_VERIFY_SLOT_ID" not in captured_envs[-1]

    # 3. Rejects invalid verify_slot_id fail-closed
    for bad_slot in (-1, True):
        with pytest.raises(WorkspaceError, match="verify_slot_id"):
            executor.execute(
                VerifyExecutionRequest(
                    checkout_path=checkout,
                    verify_cmd="true",
                    env={},
                    timeout_sec=30.0,
                    verify_slot_id=bad_slot,  # type: ignore[arg-type]
                )
            )
