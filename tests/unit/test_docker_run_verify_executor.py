"""Unit and live-Docker tests for FEAT-067: `DockerRunVerifyExecutor`."""

from __future__ import annotations

import logging
import os
import stat
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest
from forgecruise.config import (
    HostReadOnlyMount,
    VerifyCacheMount,
    VerifyCacheMountScope,
    VerifyExecutorConfig,
    VerifyExecutorMode,
)
from forgecruise.verify_executors import (
    DockerRunVerifyExecutor,
    VerifyExecutionRequest,
    inspect_docker_image_id,
    probe_docker_daemon_version,
    resolve_cache_mount_host_dir,
    resolve_docker_bin,
)
from forgecruise.workspace import (
    BoundedSubprocessResult,
    GitWorktreeSandbox,
    VerifyContext,
    WorkspaceError,
)

IMAGE_ID_V1 = "sha256:" + "1" * 64
IMAGE_ID_V2 = "sha256:" + "2" * 64
PINNED_IMAGE = f"ghcr.io/example/ci-base@{IMAGE_ID_V1}"
FLOATING_IMAGE = "python:3.12-slim"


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


def test_docker_run_argv_env_file_permissions_git_mask_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify exact hardened argv, 0600 env-file in 0700 dir, .git mask, and cleanup."""
    checkout = tmp_path / "detached-checkout"
    checkout.mkdir()
    (checkout / ".git").write_text("gitdir: /host/secret/.git/worktrees/x\n", encoding="utf-8")

    ro_dir = tmp_path / "extra-ro"
    ro_dir.mkdir()
    (ro_dir / "cert.pem").write_text("cert\n", encoding="utf-8")

    cache_root = tmp_path / "verify-cache-root"
    captured: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> BoundedSubprocessResult:
        if cmd[1:3] == ["image", "inspect"]:
            assert cmd == [
                "/usr/bin/docker",
                "image",
                "inspect",
                "--format",
                "{{.Id}}",
                "--",
                FLOATING_IMAGE,
            ]
            return BoundedSubprocessResult(
                returncode=0, stdout=f"{IMAGE_ID_V1}\n", stderr="", duration_ms=5
            )
        if cmd[1] == "run":
            env_file_vals = _extract_flag_values(cmd, "--env-file")
            assert len(env_file_vals) == 1
            env_file = Path(env_file_vals[0])
            ephemeral_dir = env_file.parent
            assert stat.S_IMODE(ephemeral_dir.stat().st_mode) == 0o700
            assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
            env_contents = _parse_env_file(env_file)

            volumes = _extract_flag_values(cmd, "-v")
            git_mask_mounts = [v for v in volumes if v.endswith(":/workspace/.git:ro")]
            assert len(git_mask_mounts) == 1
            mask_host = Path(git_mask_mounts[0].split(":", 1)[0])
            assert mask_host.is_file()
            assert mask_host.read_bytes() == b""
            assert stat.S_IMODE(mask_host.stat().st_mode) == 0o444

            captured.append(
                {
                    "cmd": list(cmd),
                    "env_file": env_file,
                    "ephemeral_dir": ephemeral_dir,
                    "mask_host": mask_host,
                    "env_contents": env_contents,
                    "docker_cli_env": dict(kwargs.get("env") or {}),
                }
            )
            return BoundedSubprocessResult(
                returncode=0, stdout="ok-inside-container\n", stderr="", duration_ms=12
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b: "/usr/bin/docker"
    )
    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", fake_run)

    cfg = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_RUN,
        image=FLOATING_IMAGE,
        workdir="/workspace",
        network="bridge",
        read_only_rootfs=True,
        tmpfs_size_mb=256,
        shm_size_mb=128,
        shell="/bin/bash",
        entrypoint_prefix=["/usr/bin/env", "--"],
        user="1234:5678",
        cache_mounts=[VerifyCacheMount(name="pip-cache", target="/cache/pip")],
        extra_ro_mounts=[HostReadOnlyMount(host_path=str(ro_dir), container_path="/ro/certs")],
    )
    executor = DockerRunVerifyExecutor(
        cfg,
        verify_cache_dir=cache_root,
        prepend_worktree_pythonpath=True,
    )
    assert executor.mode == VerifyExecutorMode.DOCKER_RUN
    assert executor.requires_clean_detached_checkout is True

    verify_ctx = VerifyContext(
        target_branch="main",
        base_sha="a" * 40,
        head_sha="b" * 40,
        spec_id="FEAT-067",
        spec_kind="feat",
        verify_stage="dispatch",
        verify_profile="default",
    )
    req = VerifyExecutionRequest(
        checkout_path=checkout,
        verify_cmd="pytest -q && echo '$HOME'",
        env={
            "PATH": "/host/venv/bin:/usr/bin",
            "VIRTUAL_ENV": "/host/venv",
            "HOME": "/tmp/fc-verify-home-host",
            "PYTHONPATH": "/host/checkout:/host/site",
            "FORGECRUISE_WORKTREE_DIR": str(checkout),
            "FORGECRUISE_REPO_DIR": "/host/secret-repo",
            "FORGECRUISE_STATE_DIR": "/host/secret-state",
            "FORGECRUISE_PROJECT_ID": "forgecruise",
            "HTTP_PROXY": "http://127.0.0.1:7890",
            "NO_PROXY": "localhost,127.0.0.1",
            "npm_config_cache": "/host/npm-cache",
            "npm_config_prefer_offline": "true",
            "PIP_CACHE_DIR": "/host/pip-cache",
            "CUSTOM_FEATURE_FLAG": "enabled",
            "GITHUB_TOKEN": "ghp_should_never_pass",
        },
        timeout_sec=60.0,
        verify_context=verify_ctx,
        project_id="forgecruise",
    )

    res = executor.execute(req)
    assert res.returncode == 0
    assert res.runtime_identity == IMAGE_ID_V1
    assert res.stdout == "ok-inside-container\n"
    assert len(captured) == 1

    rec = captured[0]
    cmd = rec["cmd"]
    # Ephemeral env-file and mask directory must be deleted in finally:
    assert not rec["env_file"].exists()
    assert not rec["mask_host"].exists()
    assert not rec["ephemeral_dir"].exists()

    # Exact hardening flags
    assert cmd[:5] == ["/usr/bin/docker", "run", "--rm", "--init", "--pull=never"]
    assert cmd[-8:-6] == ["--entrypoint", ""]
    assert "--cap-drop=ALL" in cmd
    assert "--security-opt=no-new-privileges:true" in cmd
    assert "--read-only" in cmd
    assert "--shm-size=128m" in cmd
    assert _extract_flag_values(cmd, "--network") == ["bridge"]
    assert _extract_flag_values(cmd, "--workdir") == ["/workspace"]
    assert _extract_flag_values(cmd, "--user") == ["1234:5678"]

    names = _extract_flag_values(cmd, "--name")
    assert len(names) == 1 and names[0].startswith("fc-verify-")
    nonce = names[0].removeprefix("fc-verify-")
    labels = _extract_flag_values(cmd, "--label")
    assert "forgecruise.managed=1" in labels
    assert f"forgecruise.verify_nonce={nonce}" in labels

    tmpfs = _extract_flag_values(cmd, "--tmpfs")
    assert "/tmp:rw,nosuid,nodev,size=256m" in tmpfs
    assert "/run/fc-home:rw,nosuid,nodev,size=64m" in tmpfs

    # Never pass -e or --env CLI flags
    assert "-e" not in cmd
    assert "--env" not in cmd
    assert not any(tok.startswith("-e=") or tok.startswith("--env=") for tok in cmd)

    # Mounts: checkout :rw, .git mask :ro, managed cache :rw, extra_ro :ro
    volumes = _extract_flag_values(cmd, "-v")
    assert f"{checkout.resolve()}:/workspace:rw" in volumes
    assert f"{(cache_root / 'pip-cache').resolve()}:/cache/pip:rw" in volumes
    assert f"{ro_dir.resolve()}:/ro/certs:ro" in volumes

    # Exact tail: immutable image_id + entrypoint_prefix + shell -c verify_cmd (no shell eval)
    assert cmd[-6:] == [
        IMAGE_ID_V1,
        "/usr/bin/env",
        "--",
        "/bin/bash",
        "-c",
        "pytest -q && echo '$HOME'",
    ]

    # Container-translated env assertions
    cenv = rec["env_contents"]
    assert cenv["FORGECRUISE_WORKTREE_DIR"] == "/workspace"
    assert cenv["FORGECRUISE_VERIFY_EXECUTOR"] == "docker_run"
    assert cenv["FORGECRUISE_PROJECT_ID"] == "forgecruise"
    assert cenv["FORGECRUISE_TARGET_BRANCH"] == "main"
    assert cenv["FORGECRUISE_BASE_SHA"] == "a" * 40
    assert cenv["FORGECRUISE_HEAD_SHA"] == "b" * 40
    assert cenv["FORGECRUISE_SPEC_ID"] == "FEAT-067"
    assert cenv["FORGECRUISE_SPEC_KIND"] == "feat"
    assert cenv["FORGECRUISE_VERIFY_STAGE"] == "dispatch"
    assert cenv["FORGECRUISE_VERIFY_PROFILE"] == "default"
    assert cenv["PYTHONPATH"] == "/workspace"
    assert cenv["HOME"] == "/run/fc-home"
    assert cenv["XDG_CACHE_HOME"] == "/run/fc-home/.cache"
    assert cenv["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert cenv["NO_PROXY"] == "localhost,127.0.0.1"
    assert cenv["npm_config_prefer_offline"] == "true"
    assert cenv["CUSTOM_FEATURE_FLAG"] == "enabled"

    # Host-only paths and sensitive tokens strictly omitted
    for forbidden_key in (
        "FORGECRUISE_REPO_DIR",
        "FORGECRUISE_STATE_DIR",
        "PATH",
        "VIRTUAL_ENV",
        "npm_config_cache",
        "PIP_CACHE_DIR",
        "GITHUB_TOKEN",
    ):
        assert forbidden_key not in cenv


def test_docker_run_git_dir_mask_rw_rootfs_default_user_and_symlink_git_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mask dir `.git` with empty 0555 dir, omit `--read-only` if False, reject symlink `.git`."""
    checkout = tmp_path / "repo-dir-git"
    (checkout / ".git").mkdir(parents=True)
    ((checkout / ".git") / "config").write_text("[core]\n", encoding="utf-8")

    observed: dict[str, Any] = {}

    def fake_run(cmd: list[str], **_kwargs: Any) -> BoundedSubprocessResult:
        if cmd[1:3] == ["image", "inspect"]:
            return BoundedSubprocessResult(0, f"{IMAGE_ID_V1}\n", "", 3)
        if cmd[1] == "run":
            volumes = _extract_flag_values(cmd, "-v")
            git_mask_mounts = [v for v in volumes if v.endswith(":/work/.git:ro")]
            assert len(git_mask_mounts) == 1
            mask_host = Path(git_mask_mounts[0].split(":", 1)[0])
            assert mask_host.is_dir()
            assert list(mask_host.iterdir()) == []
            assert stat.S_IMODE(mask_host.stat().st_mode) == 0o555
            env_file = Path(_extract_flag_values(cmd, "--env-file")[0])
            observed["cmd"] = list(cmd)
            observed["mask_host"] = mask_host
            observed["env"] = _parse_env_file(env_file)
            return BoundedSubprocessResult(0, "ok\n", "", 4)
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b: "/usr/bin/docker"
    )
    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", fake_run)

    cfg = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_RUN,
        image=PINNED_IMAGE,
        read_only_rootfs=False,
    )
    executor = DockerRunVerifyExecutor(cfg, prepend_worktree_pythonpath=False)
    res = executor.execute(
        VerifyExecutionRequest(checkout_path=checkout, verify_cmd="true", env={}, timeout_sec=30.0)
    )
    assert res.returncode == 0
    assert not observed["mask_host"].exists()
    assert "--read-only" not in observed["cmd"]
    assert "--tmpfs" not in observed["cmd"]
    assert _extract_flag_values(observed["cmd"], "--user") == [f"{os.getuid()}:{os.getgid()}"]
    assert _extract_flag_values(observed["cmd"], "--network") == ["none"]
    assert "HOME" not in observed["env"]
    assert "PYTHONPATH" not in observed["env"]

    # Symlinked .git must fail closed before launching Docker
    sym_checkout = tmp_path / "sym-git-checkout"
    sym_checkout.mkdir()
    (sym_checkout / ".git").symlink_to(checkout / ".git")
    with pytest.raises(WorkspaceError, match="symlinked .git"):
        executor.execute(
            VerifyExecutionRequest(
                checkout_path=sym_checkout, verify_cmd="true", env={}, timeout_sec=30.0
            )
        )


def test_docker_run_cache_mounts_and_extra_ro_mounts_security_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Enforce state_dir cache fallback, symlink rejection, and extra_ro_mounts validation."""
    checkout = tmp_path / "wt"
    checkout.mkdir()
    (checkout / ".git").write_text("gitdir: /tmp/x\n", encoding="utf-8")

    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b: "/usr/bin/docker"
    )
    docker_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> BoundedSubprocessResult:
        docker_cmds.append(list(cmd))
        if cmd[1:3] == ["image", "inspect"]:
            return BoundedSubprocessResult(0, f"{IMAGE_ID_V1}\n", "", 2)
        return BoundedSubprocessResult(0, "", "", 2)

    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", fake_run)

    # 1. state_dir fallback creates <state_dir>/verify-caches/<name>
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    cfg_cache = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_RUN,
        image=PINNED_IMAGE,
        cache_mounts=[VerifyCacheMount(name="go-mod", target="/cache/go-mod")],
    )
    ex_cache = DockerRunVerifyExecutor(cfg_cache, state_dir=state_dir)
    res = ex_cache.execute(
        VerifyExecutionRequest(checkout_path=checkout, verify_cmd="true", env={}, timeout_sec=30.0)
    )
    assert res.returncode == 0
    expected_cache = (state_dir / "verify-caches" / "go-mod").resolve()
    assert expected_cache.is_dir()
    assert f"{expected_cache}:/cache/go-mod:rw" in _extract_flag_values(docker_cmds[-1], "-v")

    # 2. Symlinked cache entry is rejected fail-closed before calling Docker
    docker_cmds.clear()
    outside = tmp_path / "outside-target"
    outside.mkdir()
    sym_cache_dir = tmp_path / "sym-caches"
    sym_cache_dir.mkdir()
    (sym_cache_dir / "go-mod").symlink_to(outside)
    ex_sym_cache = DockerRunVerifyExecutor(cfg_cache, verify_cache_dir=sym_cache_dir)
    with pytest.raises(WorkspaceError, match="symlinked cache_mount"):
        ex_sym_cache.execute(
            VerifyExecutionRequest(
                checkout_path=checkout, verify_cmd="true", env={}, timeout_sec=30.0
            )
        )
    assert docker_cmds == []

    # 3. Missing extra_ro_mounts host_path fails closed
    missing_ro = tmp_path / "does-not-exist"
    cfg_missing_ro = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_RUN,
        image=PINNED_IMAGE,
        extra_ro_mounts=[HostReadOnlyMount(host_path=str(missing_ro), container_path="/ro/data")],
    )
    with pytest.raises(WorkspaceError, match="does not exist"):
        DockerRunVerifyExecutor(cfg_missing_ro).execute(
            VerifyExecutionRequest(
                checkout_path=checkout, verify_cmd="true", env={}, timeout_sec=30.0
            )
        )

    # 4. Symlinked extra_ro_mounts host_path fails closed
    sym_ro = tmp_path / "sym-ro"
    sym_ro.symlink_to(outside)
    cfg_sym_ro = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_RUN,
        image=PINNED_IMAGE,
        extra_ro_mounts=[HostReadOnlyMount(host_path=str(sym_ro), container_path="/ro/data")],
    )
    with pytest.raises(WorkspaceError, match="symlink"):
        DockerRunVerifyExecutor(cfg_sym_ro).execute(
            VerifyExecutionRequest(
                checkout_path=checkout, verify_cmd="true", env={}, timeout_sec=30.0
            )
        )
    assert docker_cmds == []

    # 5. Newline injection in container env value fails closed before writing --env-file
    with pytest.raises(WorkspaceError, match="newline"):
        DockerRunVerifyExecutor(
            VerifyExecutorConfig(mode=VerifyExecutorMode.DOCKER_RUN, image=PINNED_IMAGE)
        ).execute(
            VerifyExecutionRequest(
                checkout_path=checkout,
                verify_cmd="true",
                env={"CUSTOM_FLAG": "safe\nLD_PRELOAD=/evil.so"},
                timeout_sec=30.0,
            )
        )
    assert docker_cmds == []


def test_docker_run_confirmed_cleanup_on_timeout_cancel_exception_and_unconfirmed_failure(
    tmp_path: Path,
    temp_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Timeout/cancel/exception run `docker rm -f` + `docker inspect`; unconfirmed fails loudly."""
    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b: "/usr/bin/docker"
    )
    cfg = VerifyExecutorConfig(mode=VerifyExecutorMode.DOCKER_RUN, image=PINNED_IMAGE)
    executor = DockerRunVerifyExecutor(cfg)

    from forgecruise.workspace import run_subprocess_bounded as real_run

    calls: list[list[str]] = []
    mode = {"scenario": "timeout_confirmed"}

    def fake_run(cmd: list[str], **kwargs: Any) -> BoundedSubprocessResult:
        if cmd[0] != "/usr/bin/docker":
            return real_run(cmd, **kwargs)
        calls.append(list(cmd))
        if cmd[1:3] == ["image", "inspect"]:
            return BoundedSubprocessResult(0, f"{IMAGE_ID_V1}\n", "", 2)
        if cmd[1] == "run":
            sc = mode["scenario"]
            if sc == "timeout_confirmed":
                return BoundedSubprocessResult(124, "partial\n", "", 1000, timed_out=True)
            if sc == "cancel_confirmed":
                return BoundedSubprocessResult(143, "", "", 500, cancelled=True)
            if sc == "timeout_still_exists":
                return BoundedSubprocessResult(124, "", "", 1000, timed_out=True)
            if sc == "timeout_daemon_unreachable":
                return BoundedSubprocessResult(124, "", "", 1000, timed_out=True)
            if sc == "host_exc_unconfirmed":
                raise RuntimeError("boom-host")
            raise AssertionError(f"Unknown scenario {sc}")
        if cmd[1:3] == ["rm", "-f"]:
            # Cleanup must NEVER inherit an already-set stop_event
            assert kwargs.get("stop_event") is None
            if mode["scenario"] == "timeout_daemon_unreachable":
                return BoundedSubprocessResult(
                    1, "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock", 5
                )
            return BoundedSubprocessResult(0, f"{cmd[3]}\n", "", 5)
        if cmd[1] == "inspect":
            assert kwargs.get("stop_event") is None
            sc = mode["scenario"]
            if sc in {"timeout_confirmed", "cancel_confirmed"}:
                return BoundedSubprocessResult(1, "", f"Error: No such object: {cmd[2]}\n", 5)
            if sc in {"timeout_still_exists", "host_exc_unconfirmed"}:
                return BoundedSubprocessResult(0, '[{"State":{"Running":true}}]\n', "", 5)
            if sc == "timeout_daemon_unreachable":
                return BoundedSubprocessResult(
                    1, "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock", 5
                )
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", fake_run)

    sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_scratch_root=tmp_path / "scratch",
        verify_executor=executor,
    )
    wt, _ = sb.prepare_worktree("FEAT-067", "fc/FEAT-067-cleanup", "main")
    try:
        # 1. Timeout with confirmed cleanup -> clean timeout result, rm -f + inspect executed
        calls.clear()
        mode["scenario"] = "timeout_confirmed"
        res_to = sb.run_verify(wt, "sleep 60", timeout_sec=5)
        assert not res_to.succeeded
        assert res_to.exit_code == 124
        assert "timed out" in res_to.stderr.lower()
        assert "unconfirmed" not in res_to.stderr.lower()
        run_cmd = [c for c in calls if c[1] == "run"][0]
        cname = _extract_flag_values(run_cmd, "--name")[0]
        assert ["/usr/bin/docker", "rm", "-f", cname] in calls
        assert ["/usr/bin/docker", "inspect", cname] in calls

        # 2. Cancellation with confirmed cleanup -> rm -f + inspect run with stop_event=None
        calls.clear()
        mode["scenario"] = "cancel_confirmed"
        stop_ev = threading.Event()
        res_cancel = sb.run_verify(wt, "sleep 60", stop_event=stop_ev)
        assert not res_cancel.succeeded
        assert res_cancel.exit_code == 143
        assert "cancelled" in res_cancel.stderr.lower()
        assert "unconfirmed" not in res_cancel.stderr.lower()
        cname_cancel = _extract_flag_values([c for c in calls if c[1] == "run"][0], "--name")[0]
        assert ["/usr/bin/docker", "rm", "-f", cname_cancel] in calls
        assert ["/usr/bin/docker", "inspect", cname_cancel] in calls

        # 3. Unconfirmed cleanup (container still exists) -> stderr diagnostic + warning log
        calls.clear()
        caplog.clear()
        mode["scenario"] = "timeout_still_exists"
        with caplog.at_level(logging.WARNING, logger="forgecruise.verify_executors"):
            res_stuck = sb.run_verify(wt, "sleep 60", timeout_sec=5)
        assert not res_stuck.succeeded
        assert "cleanup unconfirmed" in res_stuck.stderr.lower()
        assert "still exists" in res_stuck.stderr.lower()
        assert any("cleanup unconfirmed" in rec.message.lower() for rec in caplog.records)

        # 4. Unconfirmed cleanup (daemon unreachable on inspect) -> NEVER mistaken for absent!
        calls.clear()
        caplog.clear()
        mode["scenario"] = "timeout_daemon_unreachable"
        with caplog.at_level(logging.WARNING, logger="forgecruise.verify_executors"):
            res_down = sb.run_verify(wt, "sleep 60", timeout_sec=5)
        assert not res_down.succeeded
        assert "cleanup unconfirmed" in res_down.stderr.lower()
        assert "cannot connect to the docker daemon" in res_down.stderr.lower()
        assert any("cleanup unconfirmed" in rec.message.lower() for rec in caplog.records)

        # 5. Unexpected host exception with unconfirmed cleanup raises explicit WorkspaceError
        calls.clear()
        mode["scenario"] = "host_exc_unconfirmed"
        with pytest.raises(WorkspaceError, match="cleanup unconfirmed"):
            sb.run_verify(wt, "pytest -q")
    finally:
        sb.cleanup_worktree(wt)


def test_docker_run_runtime_identity_refresh_and_reuse_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Floating-tag `runtime_identity()` refreshes per call and fails closed when inspect fails."""
    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b: "/usr/bin/docker"
    )
    inspect_responses = iter(
        [
            BoundedSubprocessResult(0, f"{IMAGE_ID_V1}\n", "", 2),
            BoundedSubprocessResult(0, f"{IMAGE_ID_V2}\n", "", 2),
            BoundedSubprocessResult(1, "", "Error: No such image: python:3.12-slim", 2),
            BoundedSubprocessResult(1, "", "Error: No such image: python:3.12-slim", 2),
            BoundedSubprocessResult(1, "", "Error: No such image: python:3.12-slim", 2),
        ]
    )

    def fake_run(cmd: list[str], **_kwargs: Any) -> BoundedSubprocessResult:
        assert cmd[:4] == ["/usr/bin/docker", "image", "inspect", "--format"]
        return next(inspect_responses)

    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", fake_run)

    float_cfg = VerifyExecutorConfig(mode=VerifyExecutorMode.DOCKER_RUN, image=FLOATING_IMAGE)
    float_exec = DockerRunVerifyExecutor(float_cfg)

    # Refreshes fresh on every call (never pins stale floating-tag ID)
    assert float_exec.runtime_identity() == IMAGE_ID_V1
    assert float_exec.runtime_identity() == IMAGE_ID_V2
    # Missing image -> runtime_identity() is None, same-host & cross-host reuse both False
    assert float_exec.runtime_identity() is None
    assert float_exec.allows_same_host_reuse() is False
    assert float_exec.allows_cross_host_reuse() is False

    # execute() fails closed with WorkspaceError when local image inspect fails
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text("gitdir: /tmp/x\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="unavailable locally"):
        float_exec.execute(
            VerifyExecutionRequest(checkout_path=wt, verify_cmd="true", env={}, timeout_sec=10.0)
        )

    # Pinned image without extra_ro_mounts allows same-host & cross-host reuse
    pinned_exec = DockerRunVerifyExecutor(
        VerifyExecutorConfig(mode=VerifyExecutorMode.DOCKER_RUN, image=PINNED_IMAGE)
    )
    assert pinned_exec.allows_same_host_reuse() is True
    assert pinned_exec.allows_cross_host_reuse() is True

    # Pinned image WITH extra_ro_mounts allows same-host reuse, blocks cross-host reuse
    ro_exec = DockerRunVerifyExecutor(
        VerifyExecutorConfig(
            mode=VerifyExecutorMode.DOCKER_RUN,
            image=PINNED_IMAGE,
            extra_ro_mounts=[HostReadOnlyMount(host_path="/opt/data", container_path="/ro/data")],
        )
    )
    assert ro_exec.allows_same_host_reuse() is True
    assert ro_exec.allows_cross_host_reuse() is False


def test_docker_run_sandbox_dirty_fail_closed_tamper_detection_and_readonly_scratch_cleanup(
    temp_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify dirty rejection, host `_verify_checkout` tamper check, and RO scratch cleanup."""
    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b: "/usr/bin/docker"
    )
    cfg = VerifyExecutorConfig(mode=VerifyExecutorMode.DOCKER_RUN, image=PINNED_IMAGE)
    executor = DockerRunVerifyExecutor(cfg)
    scratch_root = tmp_path / "scratch"
    sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_scratch_root=scratch_root,
        verify_executor=executor,
        verify_transient_retries=1,
        verify_retry_backoff_sec=0.0,
    )

    wt, _ = sb.prepare_worktree("FEAT-067", "fc/FEAT-067-sandbox", "main")
    try:
        # 1. Dirty worktree fails closed before invoking Docker
        (wt / "uncommitted.txt").write_text("dirty\n", encoding="utf-8")
        with pytest.raises(WorkspaceError, match="clean committed Git checkout"):
            sb.run_verify(wt, "true")

        _git(wt, "add", "uncommitted.txt")
        _git(wt, "commit", "-m", "add uncommitted")

        # 2. Container-created read-only dir/file (0555/0444) cleaned safely on retry & teardown
        from forgecruise.workspace import run_subprocess_bounded as real_run

        attempt_counter = {"n": 0}

        def fake_ro_then_pass(cmd: list[str], **kwargs: Any) -> BoundedSubprocessResult:
            if cmd[0] != "/usr/bin/docker":
                return real_run(cmd, **kwargs)
            if cmd[1:3] == ["image", "inspect"]:
                return BoundedSubprocessResult(0, f"{IMAGE_ID_V1}\n", "", 2)
            checkout_dir = Path(kwargs["cwd"])
            attempt_counter["n"] += 1
            ro_sub = checkout_dir / f"ro-artifact-{attempt_counter['n']}"
            ro_sub.mkdir(exist_ok=True)
            ro_file = ro_sub / "locked.txt"
            ro_file.write_text("immutable\n", encoding="utf-8")
            os.chmod(ro_file, 0o444)
            os.chmod(ro_sub, 0o555)
            if attempt_counter["n"] == 1:
                return BoundedSubprocessResult(
                    1,
                    "",
                    "npm error network ECONNRESET request to https://registry.npmjs.org/x failed",
                    5,
                )
            return BoundedSubprocessResult(0, "passed-on-retry\n", "", 5)

        monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", fake_ro_then_pass)
        res_retry = sb.run_verify(wt, "npm test")
        assert res_retry.succeeded
        assert attempt_counter["n"] == 2
        # Disposable scratch checkout was completely torn down despite 0555/0444 artifacts
        assert list(scratch_root.iterdir()) == []

        # 3. Tracked file tampering inside container is caught by host `_verify_checkout`
        def fake_tamper(cmd: list[str], **kwargs: Any) -> BoundedSubprocessResult:
            if cmd[0] != "/usr/bin/docker":
                return real_run(cmd, **kwargs)
            if cmd[1:3] == ["image", "inspect"]:
                return BoundedSubprocessResult(0, f"{IMAGE_ID_V1}\n", "", 2)
            checkout_dir = Path(kwargs["cwd"])
            (checkout_dir / "uncommitted.txt").write_text("tampered\n", encoding="utf-8")
            return BoundedSubprocessResult(0, "ok\n", "", 5)

        monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", fake_tamper)
        res_tamper = sb.run_verify(wt, "pytest -q")
        assert not res_tamper.succeeded
        assert "changed HEAD, index or tracked files" in res_tamper.stderr
        assert (wt / "uncommitted.txt").read_text(encoding="utf-8") == "dirty\n"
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
def test_docker_run_live_smoke(temp_repo: Path, tmp_path: Path) -> None:
    """End-to-end live-Docker smoke test (skips cleanly if Docker daemon/image unavailable)."""
    docker_bin = resolve_docker_bin()
    if docker_bin is None:
        pytest.skip("Docker binary not available on host")
    server_ver, _err = probe_docker_daemon_version(docker_bin)
    if server_ver is None:
        pytest.skip("Docker daemon not reachable on host")
    image = _pick_local_live_docker_image(docker_bin)
    if image is None:
        pytest.skip("No local POSIX base image available (live test never pulls)")

    ro_dir = tmp_path / "live-ro"
    ro_dir.mkdir()
    (ro_dir / "token.txt").write_text("ro-fixture-ok\n", encoding="utf-8")

    cache_dir = tmp_path / "live-cache"
    scratch_root = tmp_path / "live-scratch"

    cfg = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_RUN,
        image=image,
        workdir="/work",
        network="none",
        read_only_rootfs=True,
        cache_mounts=[VerifyCacheMount(name="smoke", target="/cache/smoke")],
        extra_ro_mounts=[HostReadOnlyMount(host_path=str(ro_dir), container_path="/ro/fixture")],
    )
    executor = DockerRunVerifyExecutor(
        cfg,
        verify_cache_dir=cache_dir,
        prepend_worktree_pythonpath=True,
    )
    assert executor.runtime_identity() is not None

    sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_scratch_root=scratch_root,
        verify_executor=executor,
        prepend_worktree_pythonpath=True,
    )
    wt, _ = sb.prepare_worktree("FEAT-067", "fc/FEAT-067-live", "main")
    try:
        (wt / "hello.txt").write_text("hello-docker\n", encoding="utf-8")
        _git(wt, "add", "hello.txt")
        _git(wt, "commit", "-m", "add hello")

        smoke_cmd = (
            'test "$FORGECRUISE_WORKTREE_DIR" = "/work" && '
            'test "$FORGECRUISE_VERIFY_EXECUTOR" = "docker_run" && '
            'test "$FORGECRUISE_CHANGED_FILES_FILE" = "/run/fc-meta/changed-files.json" && '
            "test -r /run/fc-meta/changed-files.json && "
            '(! sh -c "echo bad > /run/fc-meta/changed-files.json" 2>/dev/null) && '
            'test "$HOME" = "/run/fc-home" && '
            'test "$PYTHONPATH" = "/work" && '
            'test -z "${FORGECRUISE_REPO_DIR:-}" && '
            'test -z "${FORGECRUISE_STATE_DIR:-}" && '
            "test ! -s /work/.git && "
            '(! sh -c "echo bad > /work/.git" 2>/dev/null) && '
            '(! sh -c "touch /ro/fixture/nope" 2>/dev/null) && '
            "cat /ro/fixture/token.txt && "
            "echo cached > /cache/smoke/ran.txt && "
            "mkdir -p /work/ro-out && echo ro > /work/ro-out/f && "
            "chmod 0444 /work/ro-out/f && chmod 0555 /work/ro-out && "
            "cat /work/hello.txt"
        )
        res = sb.run_verify(
            wt,
            smoke_cmd,
            verify_context=VerifyContext(spec_id="FEAT-067", verify_stage="dispatch"),
            timeout_sec=30,
        )
        assert res.succeeded, f"stderr={res.stderr}\nstdout={res.stdout}"
        assert "ro-fixture-ok" in res.stdout
        assert "hello-docker" in res.stdout
        assert (cache_dir / "smoke" / "ran.txt").read_text(encoding="utf-8").strip() == "cached"
        assert list(scratch_root.iterdir()) == []

        # Timeout cleanup confirmation against real Docker daemon (no orphan container left)
        res_timeout = sb.run_verify(wt, "sleep 30", timeout_sec=2)
        assert not res_timeout.succeeded
        assert res_timeout.exit_code == 124
        assert "cleanup unconfirmed" not in res_timeout.stderr.lower()
    finally:
        sb.cleanup_worktree(wt)


def test_docker_run_detached_verify_has_zero_nested_git_in_exported_submodules(
    temp_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FEAT-075: `docker_run` sees exported submodule files with zero nested `.git` entries."""
    from forgecruise.config import SubmoduleMode
    from forgecruise.workspace import run_subprocess_bounded

    sub_src = tmp_path / "sub-src"
    sub_src.mkdir()
    _git(sub_src, "init", "-b", "main")
    _git(sub_src, "config", "user.name", "Test")
    _git(sub_src, "config", "user.email", "test@example.com")
    (sub_src / "header.h").write_text("#define PINNED_VER 42\n", encoding="utf-8")
    _git(sub_src, "add", "header.h")
    _git(sub_src, "commit", "-m", "v1")
    sub_oid = _git(sub_src, "rev-parse", "HEAD")

    _git(temp_repo, "update-index", "--add", "--cacheinfo", f"160000,{sub_oid},vendor/libA")
    _git(temp_repo, "commit", "-m", "pin vendor/libA")

    scratch_root = tmp_path / "docker-sub-scratch"
    cfg = VerifyExecutorConfig(mode=VerifyExecutorMode.DOCKER_RUN, image=PINNED_IMAGE)
    executor = DockerRunVerifyExecutor(cfg, state_dir=tmp_path / "state")
    sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_scratch_root=scratch_root,
        verify_executor=executor,
        submodules=SubmoduleMode.INIT,
        submodule_mirrors={"vendor/libA": str(sub_src)},
    )

    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b=None: "/usr/bin/docker"
    )
    real_run = run_subprocess_bounded
    observed_nested_git: list[Path] = []
    observed_header: list[str] = []

    def _fake_docker_run(cmd: list[str], **kwargs: Any) -> BoundedSubprocessResult:
        if cmd[0] != "/usr/bin/docker":
            return real_run(cmd, **kwargs)
        if cmd[1:3] == ["image", "inspect"]:
            return BoundedSubprocessResult(0, f"{IMAGE_ID_V1}\n", "", 2)
        checkout_dir = Path(kwargs["cwd"])
        sub_dir = checkout_dir / "vendor" / "libA"
        observed_header.append((sub_dir / "header.h").read_text(encoding="utf-8"))
        # Verify zero nested `.git` files or dirs anywhere below the checkout root
        for candidate in checkout_dir.rglob(".git"):
            if candidate != checkout_dir / ".git":
                observed_nested_git.append(candidate)
        # Ensure only the root `/work/.git` mask is needed (no nested submodule mount masks)
        git_mounts = [arg for arg in cmd if ":/work/" in arg and ".git" in arg]
        assert git_mounts == [f"{git_mounts[0].split(':')[0]}:/work/.git:ro"]
        return BoundedSubprocessResult(0, "ok\n", "", 5)

    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", _fake_docker_run)
    wt, _ = sb.prepare_worktree("FEAT-075-DR", "fc/FEAT-075-dr", "main")
    try:
        res = sb.run_verify(wt, "cat vendor/libA/header.h")
        assert res.succeeded, res.stderr
        assert observed_header == ["#define PINNED_VER 42\n"]
        assert observed_nested_git == []
        assert list(scratch_root.iterdir()) == []
    finally:
        sb.cleanup_worktree(wt)

    # Container verification rejects a non-Git directory consistently even if an ancestor has `.git`
    enclosing = tmp_path / "enclosing-with-git"
    (enclosing / ".git").mkdir(parents=True)
    plain_child = enclosing / "plain-dir"
    plain_child.mkdir()
    with pytest.raises(WorkspaceError, match="non-Git directory"):
        sb.run_verify(plain_child, "true")


def test_docker_run_changed_files_manifest_ro_mount_permissions_overlap_and_cleanup(
    temp_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FEAT-076: Mount manifest `:ro` at `/run/fc-meta/changed-files.json` with `.git` masked."""
    import json as _json

    from forgecruise.verify_executors import DOCKER_RUN_CHANGED_FILES_MANIFEST_PATH
    from forgecruise.workspace import run_subprocess_bounded as real_run

    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b=None: "/usr/bin/docker"
    )
    checkout = tmp_path / "dr-manifest-wt"
    checkout.mkdir()
    (checkout / ".git").write_text("gitdir: /host/secret/.git/worktrees/m\n", encoding="utf-8")

    host_manifest = tmp_path / "host-changed-files.json"
    sample_payload = {
        "schema_version": 1,
        "complete": True,
        "verify_stage": "dispatch",
        "source_changes": [{"path": "app/a.py", "change_kind": "modified"}],
    }
    host_manifest.write_text(_json.dumps(sample_payload) + "\n", encoding="utf-8")

    # 1. Reserved /run/fc-meta overlap checks fail closed across workdir, cache & extra_ro mounts
    #    at both config-validation time (ValidationError) and executor runtime (WorkspaceError).
    from pydantic import ValidationError

    ro_src = tmp_path / "ro-src"
    ro_src.mkdir()
    base_cfg_fields = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_RUN, image=PINNED_IMAGE
    ).model_dump()
    for raw_bad, runtime_bad in (
        (
            {"mode": "docker_run", "image": PINNED_IMAGE, "workdir": "/run/fc-meta"},
            {"workdir": "/run/fc-meta"},
        ),
        (
            {
                "mode": "docker_run",
                "image": PINNED_IMAGE,
                "cache_mounts": [{"name": "meta", "target": "/run/fc-meta/c"}],
            },
            {
                "cache_mounts": [
                    VerifyCacheMount.model_construct(name="meta", target="/run/fc-meta/c")
                ]
            },
        ),
        (
            {
                "mode": "docker_run",
                "image": PINNED_IMAGE,
                "extra_ro_mounts": [
                    {
                        "host_path": str(ro_src),
                        "container_path": "/run/fc-meta/changed-files.json",
                    }
                ],
            },
            {
                "extra_ro_mounts": [
                    HostReadOnlyMount.model_construct(
                        host_path=str(ro_src),
                        container_path="/run/fc-meta/changed-files.json",
                    )
                ]
            },
        ),
    ):
        with pytest.raises(ValidationError):
            VerifyExecutorConfig.model_validate(raw_bad)
        bad_cfg = VerifyExecutorConfig.model_construct(**{**base_cfg_fields, **runtime_bad})
        with pytest.raises(WorkspaceError, match="reserved metadata path"):
            DockerRunVerifyExecutor(bad_cfg, state_dir=tmp_path / "state").execute(
                VerifyExecutionRequest(
                    checkout_path=checkout,
                    verify_cmd="true",
                    env={},
                    timeout_sec=30.0,
                    changed_files_manifest=host_manifest,
                )
            )

    # 2. Symlinked manifest fails closed
    sym_manifest = tmp_path / "sym-manifest.json"
    sym_manifest.symlink_to(host_manifest)
    with pytest.raises(WorkspaceError, match="symlinked changed-files manifest"):
        DockerRunVerifyExecutor(
            VerifyExecutorConfig(mode=VerifyExecutorMode.DOCKER_RUN, image=PINNED_IMAGE)
        ).execute(
            VerifyExecutionRequest(
                checkout_path=checkout,
                verify_cmd="true",
                env={},
                timeout_sec=30.0,
                changed_files_manifest=sym_manifest,
            )
        )

    # 3. Direct execute(): verifies :ro mount, 0444 inside 0755 dir (separate from 0700 env dir),
    #    .git mask preserved, env-file value, host path excluded, and finally: cleanup.
    observed: list[dict[str, Any]] = []

    def _fake_docker(cmd: list[str], **kwargs: Any) -> BoundedSubprocessResult:
        if cmd[0] != "/usr/bin/docker":
            return real_run(cmd, **kwargs)
        if cmd[1:3] == ["image", "inspect"]:
            return BoundedSubprocessResult(0, f"{IMAGE_ID_V1}\n", "", 2)
        if cmd[1] == "run":
            volumes = _extract_flag_values(cmd, "-v")
            meta_mounts = [
                v for v in volumes if v.endswith(f":{DOCKER_RUN_CHANGED_FILES_MANIFEST_PATH}:ro")
            ]
            assert len(meta_mounts) == 1
            staged_host = Path(meta_mounts[0].split(":", 1)[0])
            stage_dir = staged_host.parent
            assert staged_host.is_file()
            assert stat.S_IMODE(staged_host.stat().st_mode) == 0o444
            assert stat.S_IMODE(stage_dir.stat().st_mode) == 0o755

            env_file = Path(_extract_flag_values(cmd, "--env-file")[0])
            assert env_file.parent != stage_dir
            assert stat.S_IMODE(env_file.parent.stat().st_mode) == 0o700
            assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
            cenv = _parse_env_file(env_file)
            assert cenv["FORGECRUISE_CHANGED_FILES_FILE"] == DOCKER_RUN_CHANGED_FILES_MANIFEST_PATH

            # .git mask remains intact
            git_masks = [v for v in volumes if v.endswith(":/work/.git:ro")]
            assert len(git_masks) == 1

            observed.append(
                {
                    "staged_host": staged_host,
                    "stage_dir": stage_dir,
                    "content": _json.loads(staged_host.read_text(encoding="utf-8")),
                }
            )
            return BoundedSubprocessResult(0, "ok\n", "", 5)
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", _fake_docker)

    cfg = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_RUN,
        image=PINNED_IMAGE,
        read_only_rootfs=True,
        user="65534:65534",
    )
    executor = DockerRunVerifyExecutor(cfg)
    res = executor.execute(
        VerifyExecutionRequest(
            checkout_path=checkout,
            verify_cmd="true",
            env={"FORGECRUISE_CHANGED_FILES_FILE": "/host/leaked/path.json"},
            timeout_sec=30.0,
            changed_files_manifest=host_manifest,
        )
    )
    assert res.returncode == 0
    assert len(observed) == 1
    assert observed[0]["content"] == sample_payload
    assert not observed[0]["staged_host"].exists()
    assert not observed[0]["stage_dir"].exists()

    # 4. End-to-end GitWorktreeSandbox + DockerRunVerifyExecutor computes real host diff manifest
    observed.clear()
    scratch_root = tmp_path / "dr-e2e-scratch"
    sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_scratch_root=scratch_root,
        verify_executor=executor,
    )
    wt, base_sha = sb.prepare_worktree("FEAT-076-DR", "fc/FEAT-076-dr", "main")
    try:
        (wt / "app" / "dr_added.py").write_text("DR = 1\n", encoding="utf-8")
        head_sha = sb.commit_all(wt, "feat: dr added")
        res_sb = sb.run_verify(
            wt,
            "true",
            verify_context=VerifyContext(
                target_branch="main",
                base_sha=base_sha,
                target_sha=base_sha,
                head_sha=head_sha,
                verify_stage="dispatch",
            ),
        )
        assert res_sb.succeeded, res_sb.stderr
        assert len(observed) == 1
        m = observed[0]["content"]
        assert m["schema_version"] == 1
        assert m["complete"] is True
        assert m["source_changes"] == [{"path": "app/dr_added.py", "change_kind": "added"}]
        assert m["target_drift"] == []
        assert m["tested_tree_diff"] == [{"path": "app/dr_added.py", "change_kind": "added"}]
        assert not observed[0]["staged_host"].exists()
        assert not observed[0]["stage_dir"].exists()
        assert list(scratch_root.iterdir()) == []
    finally:
        sb.cleanup_worktree(wt)


def test_docker_run_forwards_idle_timeout_and_preserves_timeout_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FEAT-073: DockerRunVerifyExecutor forwards idle_timeout_sec and preserves timeout_reason."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").write_text("gitdir: /tmp/fake-gitdir\n", encoding="utf-8")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    cfg = VerifyExecutorConfig(mode=VerifyExecutorMode.DOCKER_RUN, image="python:3.12-slim")
    executor = DockerRunVerifyExecutor(cfg, state_dir=state_dir)
    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b: "/usr/bin/docker"
    )
    seen_idle: list[tuple[list[str], float | None]] = []

    def fake_bounded(cmd: list[str], **kwargs: Any) -> BoundedSubprocessResult:
        seen_idle.append((list(cmd[:3]), kwargs.get("idle_timeout_sec")))
        if cmd[1:3] == ["image", "inspect"]:
            return BoundedSubprocessResult(0, f"{IMAGE_ID_V1}\n", "", 2)
        if cmd[1] == "run":
            return BoundedSubprocessResult(
                124, "partial\n", "", 1500, timed_out=True, timeout_reason="idle"
            )
        if cmd[1] == "rm":
            return BoundedSubprocessResult(0, "ok\n", "", 2)
        if cmd[1] == "inspect":
            # Simulate confirmed absence first, then unconfirmed on second run
            if len(seen_idle) <= 4:
                return BoundedSubprocessResult(1, "", "Error: No such object: fc\n", 2)
            return BoundedSubprocessResult(0, '[{"State":{"Running":true}}]\n', "", 2)
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", fake_bounded)

    # 1. Confirmed cleanup preserves timeout_reason='idle' and only passes idle_timeout_sec to run
    res_ok_cleanup = executor.execute(
        VerifyExecutionRequest(
            checkout_path=checkout,
            verify_cmd="pytest -q",
            env={},
            timeout_sec=120.0,
            idle_timeout_sec=45.0,
        )
    )
    assert res_ok_cleanup.timed_out is True
    assert res_ok_cleanup.timeout_reason == "idle"
    assert any(cmd[1] == "run" and idle == 45.0 for cmd, idle in seen_idle)
    assert all(idle is None for cmd, idle in seen_idle if cmd[1] != "run")

    # 2. Unconfirmed cleanup path also preserves timeout_reason='idle'
    res_bad_cleanup = executor.execute(
        VerifyExecutionRequest(
            checkout_path=checkout,
            verify_cmd="pytest -q",
            env={},
            timeout_sec=120.0,
            idle_timeout_sec=45.0,
        )
    )
    assert res_bad_cleanup.timed_out is True
    assert res_bad_cleanup.timeout_reason == "idle"
    assert "cleanup unconfirmed" in res_bad_cleanup.stderr.lower()


def test_docker_run_research_replay_qualification_gate() -> None:
    """FEAT-084: Isolated replay rejects extra_ro_mounts, cache_mounts, floating tags, & network."""
    from forgecruise.config import ResearchIsolationMode
    from forgecruise.verify_executors import (
        ReplayIsolationError,
        qualify_research_replay_executor,
    )

    clean = DockerRunVerifyExecutor(
        VerifyExecutorConfig(
            mode=VerifyExecutorMode.DOCKER_RUN,
            image=PINNED_IMAGE,
            network="none",
            read_only_rootfs=True,
        )
    )
    qual = qualify_research_replay_executor(
        clean,
        require_isolated=True,
        search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
    )
    assert qual.isolation_mode == ResearchIsolationMode.ISOLATED_CONTAINER
    assert qual.image == PINNED_IMAGE

    bad_configs = [
        (
            "extra_ro_mounts",
            VerifyExecutorConfig(
                mode=VerifyExecutorMode.DOCKER_RUN,
                image=PINNED_IMAGE,
                network="none",
                read_only_rootfs=True,
                extra_ro_mounts=[
                    HostReadOnlyMount(host_path="/opt/data", container_path="/mnt/data")
                ],
            ),
        ),
        (
            "cache_mounts",
            VerifyExecutorConfig(
                mode=VerifyExecutorMode.DOCKER_RUN,
                image=PINNED_IMAGE,
                network="none",
                read_only_rootfs=True,
                cache_mounts=[VerifyCacheMount(name="pip", target="/cache/pip")],
            ),
        ),
        (
            "@sha256:",
            VerifyExecutorConfig(
                mode=VerifyExecutorMode.DOCKER_RUN,
                image=FLOATING_IMAGE,
                network="none",
                read_only_rootfs=True,
            ),
        ),
        (
            "network='none'",
            VerifyExecutorConfig(
                mode=VerifyExecutorMode.DOCKER_RUN,
                image=PINNED_IMAGE,
                network="bridge",
                read_only_rootfs=True,
            ),
        ),
        (
            "read_only_rootfs=True",
            VerifyExecutorConfig(
                mode=VerifyExecutorMode.DOCKER_RUN,
                image=PINNED_IMAGE,
                network="none",
                read_only_rootfs=False,
            ),
        ),
    ]
    for expected_msg, cfg in bad_configs:
        with pytest.raises(ReplayIsolationError, match=expected_msg):
            qualify_research_replay_executor(
                DockerRunVerifyExecutor(cfg),
                require_isolated=True,
            )


def test_docker_run_per_slot_cache_resolution_disjointness_and_fail_closed_guards(
    tmp_path: Path,
) -> None:
    """FEAT-089: `per_slot` paths are strictly disjoint across scopes/projects/workspaces."""
    shared_cache_root = tmp_path / "shared-verify-cache"
    state_ws1_a = tmp_path / "ws1" / "state-a"
    state_ws1_b = tmp_path / "ws1" / "state-b"
    state_ws2_a = tmp_path / "ws2" / "state-a"
    state_single_1 = tmp_path / "single1" / "state"
    state_single_2 = tmp_path / "single2" / "state"
    for d in (state_ws1_a, state_ws1_b, state_ws2_a, state_single_1, state_single_2):
        d.mkdir(parents=True)

    mount_shared = VerifyCacheMount(
        name="cmake-build", target="/cache/build", scope=VerifyCacheMountScope.SHARED
    )
    mount_per_slot = VerifyCacheMount(
        name="cmake-build", target="/cache/build", scope=VerifyCacheMountScope.PER_SLOT
    )

    # 1. Mixed scopes, named projects, same project_id across workspaces, unnamed single-repos
    p_shared = resolve_cache_mount_host_dir(
        mount_shared,
        verify_cache_dir=shared_cache_root,
        state_dir=state_ws1_a,
        workdir="/work",
        create=True,
    )
    p_ws1_a_s0 = resolve_cache_mount_host_dir(
        mount_per_slot,
        verify_cache_dir=shared_cache_root,
        state_dir=state_ws1_a,
        workdir="/work",
        create=True,
        slot_id=0,
        project_id="proj-a",
    )
    p_ws1_a_s1 = resolve_cache_mount_host_dir(
        mount_per_slot,
        verify_cache_dir=shared_cache_root,
        state_dir=state_ws1_a,
        workdir="/work",
        create=True,
        slot_id=1,
        project_id="proj-a",
    )
    p_ws1_b_s0 = resolve_cache_mount_host_dir(
        mount_per_slot,
        verify_cache_dir=shared_cache_root,
        state_dir=state_ws1_b,
        workdir="/work",
        create=True,
        slot_id=0,
        project_id="proj-b",
    )
    p_ws2_a_s0 = resolve_cache_mount_host_dir(
        mount_per_slot,
        verify_cache_dir=shared_cache_root,
        state_dir=state_ws2_a,
        workdir="/work",
        create=True,
        slot_id=0,
        project_id="proj-a",
    )
    p_single1_s0 = resolve_cache_mount_host_dir(
        mount_per_slot,
        verify_cache_dir=shared_cache_root,
        state_dir=state_single_1,
        workdir="/work",
        create=True,
        slot_id=0,
        project_id=None,
    )
    p_single2_s0 = resolve_cache_mount_host_dir(
        mount_per_slot,
        verify_cache_dir=shared_cache_root,
        state_dir=state_single_2,
        workdir="/work",
        create=True,
        slot_id=0,
        project_id="",
    )

    all_paths = [
        p_shared,
        p_ws1_a_s0,
        p_ws1_a_s1,
        p_ws1_b_s0,
        p_ws2_a_s0,
        p_single1_s0,
        p_single2_s0,
    ]
    for i, path_a in enumerate(all_paths):
        assert path_a.is_dir()
        for j, path_b in enumerate(all_paths):
            if i == j:
                continue
            assert path_a != path_b
            assert not path_a.is_relative_to(path_b), f"{path_a} nested in {path_b}"
            assert not path_b.is_relative_to(path_a), f"{path_b} nested in {path_a}"

    assert p_shared == (shared_cache_root / "cmake-build").resolve()
    assert p_ws1_a_s0.parent.parent.parent == (shared_cache_root / ".per-slot").resolve()
    assert p_ws1_a_s0.parent.name.startswith("proj-proj-a-")
    assert p_ws2_a_s0.parent.name.startswith("proj-proj-a-")
    assert p_ws1_a_s0.parent.name != p_ws2_a_s0.parent.name
    assert p_single1_s0.parent.name.startswith("ctx-")
    assert p_single2_s0.parent.name.startswith("ctx-")
    assert p_single1_s0.parent.name != p_single2_s0.parent.name

    # State-dir fallback (verify_cache_dir=None) uses <state_dir>/verify-caches/.per-slot/...
    p_state_fallback = resolve_cache_mount_host_dir(
        mount_per_slot,
        verify_cache_dir=None,
        state_dir=state_single_1,
        workdir="/work",
        create=True,
        slot_id=0,
        project_id="ignored-in-state-dir",
    )
    assert (
        p_state_fallback
        == (state_single_1 / "verify-caches" / ".per-slot" / "cmake-build" / "slot-0").resolve()
    )

    # 2. Reject missing/invalid slot_id, missing state_dir, and invalid project_id
    for bad_slot in (None, -1, True):
        with pytest.raises(WorkspaceError, match="verify_slot_id"):
            resolve_cache_mount_host_dir(
                mount_per_slot,
                verify_cache_dir=shared_cache_root,
                state_dir=state_ws1_a,
                workdir="/work",
                create=True,
                slot_id=bad_slot,  # type: ignore[arg-type]
                project_id="proj-a",
            )

    with pytest.raises(WorkspaceError, match="requires `state_dir`"):
        resolve_cache_mount_host_dir(
            mount_per_slot,
            verify_cache_dir=shared_cache_root,
            state_dir=None,
            workdir="/work",
            create=True,
            slot_id=0,
            project_id="proj-a",
        )

    for bad_pid in ("../escape", "a/b", "a:b", "a..b", "   ", "-leading"):
        with pytest.raises(WorkspaceError, match="project_id"):
            resolve_cache_mount_host_dir(
                mount_per_slot,
                verify_cache_dir=shared_cache_root,
                state_dir=state_ws1_a,
                workdir="/work",
                create=True,
                slot_id=0,
                project_id=bad_pid,
            )

    # 3. Symlinked .per-slot, namespace, slot-N dirs, and quarantine markers fail closed
    outside = tmp_path / "outside-target"
    outside.mkdir()

    # (a) symlinked .per-slot
    root_a = tmp_path / "sym-a"
    root_a.mkdir()
    (root_a / ".per-slot").symlink_to(outside)
    with pytest.raises(WorkspaceError, match="symlink"):
        resolve_cache_mount_host_dir(
            mount_per_slot,
            verify_cache_dir=root_a,
            state_dir=state_ws1_a,
            workdir="/work",
            create=True,
            slot_id=0,
            project_id="proj-a",
        )

    # (b) symlinked namespace dir
    root_b = tmp_path / "sym-b"
    ns_parent = root_b / ".per-slot" / "cmake-build"
    ns_parent.mkdir(parents=True)
    ns_name = p_ws1_a_s0.parent.name
    (ns_parent / ns_name).symlink_to(outside)
    with pytest.raises(WorkspaceError, match="symlink"):
        resolve_cache_mount_host_dir(
            mount_per_slot,
            verify_cache_dir=root_b,
            state_dir=state_ws1_a,
            workdir="/work",
            create=True,
            slot_id=0,
            project_id="proj-a",
        )

    # (c) symlinked slot-0 dir
    root_c = tmp_path / "sym-c"
    slot_parent = root_c / ".per-slot" / "cmake-build" / ns_name
    slot_parent.mkdir(parents=True)
    (slot_parent / "slot-0").symlink_to(outside)
    with pytest.raises(WorkspaceError, match="symlink"):
        resolve_cache_mount_host_dir(
            mount_per_slot,
            verify_cache_dir=root_c,
            state_dir=state_ws1_a,
            workdir="/work",
            create=True,
            slot_id=0,
            project_id="proj-a",
        )

    # (d) symlinked quarantine marker in read-only probe fails closed
    root_d = tmp_path / "sym-d"
    marker_parent = root_d / ".per-slot" / "cmake-build" / ns_name
    marker_parent.mkdir(parents=True)
    marker_target = tmp_path / "fake-marker.json"
    marker_target.write_text('{"container_name":"fc-verify-1","nonce":"1","slot_id":0}\n')
    (marker_parent / ".slot-0.quarantined.json").symlink_to(marker_target)
    with pytest.raises(WorkspaceError, match="quarantine marker"):
        resolve_cache_mount_host_dir(
            mount_per_slot,
            verify_cache_dir=root_d,
            state_dir=state_ws1_a,
            workdir="/work",
            create=False,
            slot_id=0,
            project_id="proj-a",
        )


def test_docker_run_per_slot_env_export_write_ahead_quarantine_and_cross_process_recovery(
    temp_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FEAT-089: Verify FORGECRUISE_VERIFY_SLOT_ID, write-ahead markers, rollback, and recovery."""
    import json as _json

    from forgecruise._safe_files import atomic_write_bytes_nofollow as real_atomic_write
    from forgecruise.workspace import run_subprocess_bounded as real_run

    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _b: "/usr/bin/docker"
    )
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    cache_root = tmp_path / "cache-root"

    cfg_two_mounts = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_RUN,
        image=PINNED_IMAGE,
        cache_mounts=[
            VerifyCacheMount(
                name="build-a", target="/cache/build-a", scope=VerifyCacheMountScope.PER_SLOT
            ),
            VerifyCacheMount(
                name="build-b", target="/cache/build-b", scope=VerifyCacheMountScope.PER_SLOT
            ),
        ],
    )

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").write_text("gitdir: /host/secret/.git/worktrees/x\n", encoding="utf-8")

    # 1. Rollback provisional markers and refuse to launch docker run if 2nd marker write fails
    docker_run_calls: list[list[str]] = []
    write_count = {"n": 0}

    def fail_second_write(*args: Any, **kwargs: Any) -> None:
        write_count["n"] += 1
        if write_count["n"] == 2:
            raise OSError(28, "No space left on device")
        real_atomic_write(*args, **kwargs)

    def fake_docker_simple(cmd: list[str], **kwargs: Any) -> BoundedSubprocessResult:
        if cmd[0] != "/usr/bin/docker":
            return real_run(cmd, **kwargs)
        if cmd[1:3] == ["image", "inspect"]:
            return BoundedSubprocessResult(0, f"{IMAGE_ID_V1}\n", "", 2)
        if cmd[1] == "run":
            docker_run_calls.append(list(cmd))
            return BoundedSubprocessResult(0, "ok\n", "", 2)
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(
        "forgecruise.verify_executors.atomic_write_bytes_nofollow", fail_second_write
    )
    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", fake_docker_simple)

    exec_rollback = DockerRunVerifyExecutor(
        cfg_two_mounts, state_dir=state_dir, verify_cache_dir=cache_root
    )
    with pytest.raises(WorkspaceError, match="write-ahead quarantine marker"):
        exec_rollback.execute(
            VerifyExecutionRequest(
                checkout_path=checkout,
                verify_cmd="true",
                env={"FORGECRUISE_VERIFY_SLOT_ID": "999"},
                timeout_sec=30.0,
                project_id="cpp-app",
                verify_slot_id=0,
            )
        )
    assert docker_run_calls == []
    # First provisional marker was rolled back cleanly!
    slot_a_dir = resolve_cache_mount_host_dir(
        cfg_two_mounts.cache_mounts[0],
        verify_cache_dir=cache_root,
        state_dir=state_dir,
        workdir="/work",
        create=False,
        slot_id=0,
        project_id="cpp-app",
    )
    marker_a = slot_a_dir.parent / ".slot-0.quarantined.json"
    assert not marker_a.exists()

    # Restore real atomic_write_bytes_nofollow for remaining checks
    monkeypatch.setattr(
        "forgecruise.verify_executors.atomic_write_bytes_nofollow", real_atomic_write
    )

    # 2. Normal exit: exports FORGECRUISE_VERIFY_SLOT_ID (overriding spoofed host env), writes
    #    0600 provisional markers BEFORE docker run, and clears them on normal completion
    observed_during_run: list[dict[str, Any]] = []
    scenario = {"mode": "normal", "inspect_absent": False}

    def fake_docker_lifecycle(cmd: list[str], **kwargs: Any) -> BoundedSubprocessResult:
        if cmd[0] != "/usr/bin/docker":
            return real_run(cmd, **kwargs)
        if cmd[1:3] == ["image", "inspect"]:
            return BoundedSubprocessResult(0, f"{IMAGE_ID_V1}\n", "", 2)
        if cmd[1] == "run":
            docker_run_calls.append(list(cmd))
            env_file = Path(_extract_flag_values(cmd, "--env-file")[0])
            cenv = _parse_env_file(env_file)
            cname = _extract_flag_values(cmd, "--name")[0]
            # Marker MUST already be persisted on disk with mode 0600 before docker run executes!
            assert marker_a.is_file()
            assert stat.S_IMODE(marker_a.stat().st_mode) == 0o600
            marker_data = _json.loads(marker_a.read_text(encoding="utf-8"))
            assert marker_data["container_name"] == cname
            assert marker_data["slot_id"] == 0
            observed_during_run.append({"cenv": cenv, "cname": cname, "marker": marker_data})
            if scenario["mode"] == "normal":
                return BoundedSubprocessResult(0, "ok\n", "", 5)
            if scenario["mode"] in {"timeout_confirmed", "timeout_unconfirmed"}:
                return BoundedSubprocessResult(124, "", "", 100, timed_out=True)
            raise AssertionError(f"Unknown scenario: {scenario['mode']}")
        if cmd[1:3] == ["rm", "-f"]:
            return BoundedSubprocessResult(0, f"{cmd[3]}\n", "", 2)
        if cmd[1] == "inspect":
            if scenario["mode"] == "timeout_confirmed" or scenario["inspect_absent"]:
                return BoundedSubprocessResult(1, "", f"Error: No such object: {cmd[2]}\n", 2)
            return BoundedSubprocessResult(0, '[{"State":{"Running":true}}]\n', "", 2)
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", fake_docker_lifecycle)

    # Normal run clears marker and exports FORGECRUISE_VERIFY_SLOT_ID=0 (not spoofed 999)
    res_ok = exec_rollback.execute(
        VerifyExecutionRequest(
            checkout_path=checkout,
            verify_cmd="true",
            env={"FORGECRUISE_VERIFY_SLOT_ID": "999"},
            timeout_sec=30.0,
            project_id="cpp-app",
            verify_slot_id=0,
        )
    )
    assert res_ok.returncode == 0
    assert observed_during_run[-1]["cenv"]["FORGECRUISE_VERIFY_SLOT_ID"] == "0"
    assert not marker_a.exists()

    # Spoofed host env is stripped when verify_slot_id is None (shared/no per_slot mounts)
    cfg_no_perslot = VerifyExecutorConfig(mode=VerifyExecutorMode.DOCKER_RUN, image=PINNED_IMAGE)
    no_slot_env: dict[str, str] = {}

    def fake_no_slot(cmd: list[str], **_kwargs: Any) -> BoundedSubprocessResult:
        if cmd[1:3] == ["image", "inspect"]:
            return BoundedSubprocessResult(0, f"{IMAGE_ID_V1}\n", "", 2)
        if cmd[1] == "run":
            no_slot_env.update(_parse_env_file(Path(_extract_flag_values(cmd, "--env-file")[0])))
            return BoundedSubprocessResult(0, "ok\n", "", 2)
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", fake_no_slot)
    DockerRunVerifyExecutor(cfg_no_perslot).execute(
        VerifyExecutionRequest(
            checkout_path=checkout,
            verify_cmd="true",
            env={"FORGECRUISE_VERIFY_SLOT_ID": "777"},
            timeout_sec=30.0,
            verify_slot_id=None,
        )
    )
    assert "FORGECRUISE_VERIFY_SLOT_ID" not in no_slot_env

    # 3. Confirmed timeout cleanup clears markers and allows normal reuse
    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", fake_docker_lifecycle)
    scenario["mode"] = "timeout_confirmed"
    res_tc = exec_rollback.execute(
        VerifyExecutionRequest(
            checkout_path=checkout,
            verify_cmd="sleep 60",
            env={},
            timeout_sec=5.0,
            project_id="cpp-app",
            verify_slot_id=0,
        )
    )
    assert res_tc.timed_out is True
    assert not marker_a.exists()

    # 4. Unconfirmed cleanup leaves marker intact across a brand-new DockerRunVerifyExecutor
    #    instance (simulating fresh `run once`), refuses launch without leaking semaphore,
    #    and self-clears once `docker inspect` confirms container absence!
    scenario["mode"] = "timeout_unconfirmed"
    scenario["inspect_absent"] = False
    verify_sem = threading.Semaphore(1)
    sb1 = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        state_dir=state_dir,
        project_id="cpp-app",
        verify_cache_dir=str(cache_root),
        verify_scratch_root=tmp_path / "scratch-1",
        verify_executor=DockerRunVerifyExecutor(
            cfg_two_mounts, state_dir=state_dir, verify_cache_dir=cache_root
        ),
        verify_semaphore=verify_sem,
    )
    wt, _ = sb1.prepare_worktree("FEAT-089", "fc/FEAT-089-quarantine", "main")
    try:
        res_unconf = sb1.run_verify(wt, "sleep 60", timeout_sec=5)
        assert not res_unconf.succeeded
        assert "cleanup unconfirmed" in res_unconf.stderr.lower()
        assert marker_a.is_file()
        stuck_cname = observed_during_run[-1]["cname"]

        # Brand-new executor + sandbox instance (fresh `run once` process) fails closed while
        # container is still alive, does NOT spawn `docker run`, and releases semaphore capacity!
        docker_run_calls.clear()
        sb2 = GitWorktreeSandbox(
            temp_repo,
            protected_paths=[],
            state_dir=state_dir,
            project_id="cpp-app",
            verify_cache_dir=str(cache_root),
            verify_scratch_root=tmp_path / "scratch-2",
            verify_executor=DockerRunVerifyExecutor(
                cfg_two_mounts, state_dir=state_dir, verify_cache_dir=cache_root
            ),
            verify_semaphore=verify_sem,
        )
        with pytest.raises(WorkspaceError) as exc_info:
            sb2.run_verify(wt, "true", timeout_sec=5)
        err_text = str(exc_info.value)
        assert "slot-0" in err_text
        assert stuck_cname in err_text
        assert f"docker rm -f {stuck_cname}" in err_text
        assert docker_run_calls == []
        # Verify semaphore was NOT leaked
        assert verify_sem.acquire(blocking=False) is True
        verify_sem.release()

        # Once `docker inspect` confirms absence, fresh executor auto-clears marker & reuses slot-0
        scenario["mode"] = "normal"
        scenario["inspect_absent"] = True
        res_recovered = sb2.run_verify(wt, "true", timeout_sec=5)
        assert res_recovered.succeeded, res_recovered.stderr
        assert observed_during_run[-1]["cenv"]["FORGECRUISE_VERIFY_SLOT_ID"] == "0"
        assert not marker_a.exists()
    finally:
        sb1.cleanup_worktree(wt)


@pytest.mark.parametrize("exit_code", [-9, 125, 1])
def test_per_slot_lock_covers_inspection_through_abnormal_client_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int
) -> None:
    from dataclasses import replace

    state = tmp_path / "state"
    state.mkdir()
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").mkdir()
    mounts = [
        VerifyCacheMount(name=name, target=f"/cache/{name}", scope=VerifyCacheMountScope.PER_SLOT)
        for name in ("b", "a")
    ]
    cfg = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_RUN, image=PINNED_IMAGE, cache_mounts=mounts
    )
    request = VerifyExecutionRequest(
        checkout_path=checkout, verify_cmd="true", env={}, timeout_sec=5, verify_slot_id=0
    )
    monkeypatch.setattr("forgecruise.verify_executors.resolve_docker_bin", lambda _: "/bin/docker")
    calls: list[str] = []
    absent = False

    def assert_busy() -> None:
        # Independent executors sharing even one mount must fail before inspecting Docker.
        with monkeypatch.context() as patch:
            patch.setattr(
                "forgecruise.workspace.run_subprocess_bounded",
                lambda *a, **kw: pytest.fail("contender reached Docker"),
            )
            for mount in mounts:
                other = cfg.model_copy(update={"cache_mounts": [mount]})
                with pytest.raises(WorkspaceError, match="slot-0.*in use"):
                    DockerRunVerifyExecutor(other, state_dir=state).execute(request)

    def docker(cmd: list[str], **kwargs: Any) -> BoundedSubprocessResult:
        calls.append(cmd[1])
        if cmd[1] == "image":
            if len(calls) == 1:
                assert_busy()
            return BoundedSubprocessResult(0, IMAGE_ID_V1, "", 1)
        if cmd[1] == "run":
            return BoundedSubprocessResult(exit_code, "", "client failed", 1)
        if cmd[1] == "rm":
            if not absent:
                assert_busy()
            return BoundedSubprocessResult(1, "", "daemon unavailable", 1)
        assert cmd[1] == "inspect"
        if absent:
            return BoundedSubprocessResult(1, "", f"Error: No such object: {cmd[2]}", 1)
        return BoundedSubprocessResult(0, "still running", "", 1)

    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", docker)
    executor = DockerRunVerifyExecutor(cfg, state_dir=state)
    result = executor.execute(request)
    assert calls == ["image", "run", "rm", "inspect"]
    assert result.returncode == exit_code and "cleanup unconfirmed" in result.stderr
    markers = list(state.rglob(".slot-0.quarantined.json"))
    assert len(markers) == 2
    with pytest.raises(WorkspaceError, match="quarantined"):
        DockerRunVerifyExecutor(cfg, state_dir=state).execute(request)
    assert calls.count("run") == 1
    absent = True
    assert executor.execute(replace(request, verify_slot_id=1)).returncode == exit_code
    assert all(marker.exists() for marker in markers)
    retry = executor.execute(request)
    assert retry.returncode == exit_code and retry.stderr == "client failed"
    assert not list(state.rglob("*.quarantined.json"))


def test_docker_replay_deadline_spent_during_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]
    (tmp_path / ".git").mkdir()

    def inspect(cmd: list[str], **kwargs: Any) -> BoundedSubprocessResult:
        assert cmd[1:3] == ["image", "inspect"]
        assert kwargs["timeout_sec"] == pytest.approx(0.2)
        now[0] += 0.4
        return BoundedSubprocessResult(0, f"{IMAGE_ID_V1}\n", "", 400)

    monkeypatch.setattr("forgecruise.verify_executors.time.monotonic", lambda: now[0])
    monkeypatch.setattr(
        "forgecruise.verify_executors.resolve_docker_bin", lambda _: "/usr/bin/docker"
    )
    monkeypatch.setattr("forgecruise.workspace.run_subprocess_bounded", inspect)
    executor = DockerRunVerifyExecutor(
        VerifyExecutorConfig(mode=VerifyExecutorMode.DOCKER_RUN, image=PINNED_IMAGE),
        prepend_worktree_pythonpath=False,
    )
    with pytest.raises(WorkspaceError, match="deadline expired"):
        executor.execute(
            VerifyExecutionRequest(
                checkout_path=tmp_path,
                verify_cmd="true",
                env={},
                timeout_sec=0.2,
                deadline_monotonic=0.2,
            )
        )
