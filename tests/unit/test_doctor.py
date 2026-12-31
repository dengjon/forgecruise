"""Unit tests for `forgecruise.doctor` including `docker_run` and `docker_exec` diagnostics."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from forgecruise.ade.orca import OrcaCLIClient
from forgecruise.config import (
    BranchPolicyRule,
    HostKind,
    ProjectConfig,
    ResearchPolicyConfig,
    RunnerKind,
    SandboxKind,
    VerifyCacheMount,
    VerifyCacheMountScope,
    VerifyExecutorConfig,
    VerifyExecutorMode,
    WorkspaceConfig,
    load_config,
    local_overrides_path,
    save_config,
    save_project_config,
    save_workspace_config,
)
from forgecruise.doctor import (
    _parse_merge_tree_help_supports_merge_base,
    _probe_git_merge_tree_merge_base_support,
    render_doctor_table,
    run_doctor,
)
from forgecruise.models import MergeStrategy, SpecContract, SpecKind, SpecStatus
from forgecruise.research.models import (
    OptimizationTask,
    ResearchBudget,
    ResearchContract,
)
from forgecruise.specs import FilesystemSpecStore
from forgecruise.workspace import BoundedSubprocessResult
from rich.console import Console

PINNED_ID = "sha256:" + "a" * 64
PINNED_IMAGE = f"ghcr.io/example/ci-base@{PINNED_ID}"
FLOATING_IMAGE = "python:3.12-slim"


def _init_git_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return repo


def _write_fake_docker(
    path: Path,
    *,
    version_out: str = "27.5.1",
    version_rc: int = 0,
    version_err: str = "",
    inspect_map: dict[str, tuple[int, str, str]] | None = None,
    container_inspect_map: dict[str, tuple[int, str, str]] | None = None,
) -> Path:
    script = path / "fake-docker"
    mapping = inspect_map or {}
    ctr_mapping = container_inspect_map or {}
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"VERSION_RC = {version_rc!r}\n"
        f"VERSION_OUT = {version_out!r}\n"
        f"VERSION_ERR = {version_err!r}\n"
        f"INSPECT_MAP = {json.dumps(mapping)}\n"
        f"CTR_INSPECT_MAP = {json.dumps(ctr_mapping)}\n"
        "args = sys.argv[1:]\n"
        "if args[:1] == ['version']:\n"
        "    if VERSION_OUT:\n"
        "        sys.stdout.write(VERSION_OUT + '\\n')\n"
        "    if VERSION_ERR:\n"
        "        sys.stderr.write(VERSION_ERR + '\\n')\n"
        "    sys.exit(VERSION_RC)\n"
        "if args[:2] == ['image', 'inspect']:\n"
        "    img = args[-1]\n"
        "    rc, out, err = INSPECT_MAP.get(img, (1, '', f'Error: No such image: {img}'))\n"
        "    if out:\n"
        "        sys.stdout.write(out + '\\n')\n"
        "    if err:\n"
        "        sys.stderr.write(err + '\\n')\n"
        "    sys.exit(rc)\n"
        "if args[:1] == ['inspect']:\n"
        "    ctr = args[-1]\n"
        "    rc, out, err = CTR_INSPECT_MAP.get(\n"
        "        ctr, (1, '', f'Error: No such object: {ctr}')\n"
        "    )\n"
        "    if out:\n"
        "        sys.stdout.write(out + '\\n')\n"
        "    if err:\n"
        "        sys.stderr.write(err + '\\n')\n"
        "    sys.exit(rc)\n"
        "sys.stderr.write(f'unexpected docker subcommand: {args}\\n')\n"
        "sys.exit(99)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def test_doctor_host_mode_is_zero_overhead_and_never_probes_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`mode: host` must never require Docker or probe the Docker daemon."""
    repo = _init_git_repo(tmp_path / "host-repo")
    save_config(
        repo,
        ProjectConfig(
            project_name="host-demo",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
        ),
    )

    def _forbid_docker(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Docker must never be probed when verify_executor.mode == 'host'")

    monkeypatch.setattr("forgecruise.doctor.resolve_docker_bin", _forbid_docker)
    monkeypatch.setattr("forgecruise.doctor.probe_docker_daemon_version", _forbid_docker)
    monkeypatch.setattr("forgecruise.doctor.inspect_docker_image_id", _forbid_docker)

    result = run_doctor(repo)
    assert result.exit_code == 0
    assert result.report["ok"] is True
    assert result.report["verify_executor_ok"] is True
    ve = result.report["verify_executor"]
    assert ve["mode"] == "host"
    assert ve["ok"] is True
    assert ve["docker_checked"] is False

    buf = io.StringIO()
    render_doctor_table(result, Console(file=buf, width=140, force_terminal=False))
    rendered = buf.getvalue()
    assert "Verify Executor" in rendered
    assert "OK (host)" in rendered


def test_doctor_docker_run_healthy_pinned_floating_mounts_and_read_only(tmp_path: Path) -> None:
    """`doctor` verifies Docker daemon, image ID, pin status, worktree_root, and mounts."""
    repo = _init_git_repo(tmp_path / "docker-ok-repo")
    wt_root = tmp_path / "wt-root"
    wt_root.mkdir()
    ro_dir = tmp_path / "ro-certs"
    ro_dir.mkdir()
    cache_root = tmp_path / "not-yet-created-cache"

    fake_docker = _write_fake_docker(
        tmp_path,
        version_out="28.1.0",
        inspect_map={
            PINNED_IMAGE: (0, PINNED_ID, ""),
            FLOATING_IMAGE: (0, "sha256:" + "b" * 64, ""),
        },
    )

    # 1. Pinned image + valid worktree_root + valid extra_ro_mounts + read-only cache_mounts
    save_config(
        repo,
        ProjectConfig(
            project_name="docker-pinned",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            verify_executor=VerifyExecutorConfig(
                mode=VerifyExecutorMode.DOCKER_RUN,
                image=PINNED_IMAGE,
                cache_mounts=[VerifyCacheMount(name="pip", target="/cache/pip")],
            ),
        ),
    )
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "worktree_root": str(wt_root),
                "verify_cache_dir": str(cache_root),
                "verify_executor": {
                    "docker_bin": str(fake_docker),
                    "extra_ro_mounts": [{"host_path": str(ro_dir), "container_path": "/ro/certs"}],
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    res_pinned = run_doctor(repo)
    assert res_pinned.exit_code == 0, res_pinned.report
    assert res_pinned.report["ok"] is True
    assert res_pinned.report["verify_executor_ok"] is True
    ve_p = res_pinned.report["verify_executor"]
    assert ve_p["mode"] == "docker_run"
    assert ve_p["docker_available"] is True
    assert ve_p["daemon_reachable"] is True
    assert ve_p["docker_server_version"] == "28.1.0"
    assert ve_p["image_present"] is True
    assert ve_p["image_id"] == PINNED_ID
    assert ve_p["image_digest_pinned"] is True
    assert ve_p["image_pin_status"] == "digest-pinned"
    assert ve_p["worktree_root_ok"] is True
    assert ve_p["extra_ro_mounts_ok"] is True
    assert ve_p["cache_mounts_ok"] is True
    assert ve_p["warnings"] == []
    # Doctor MUST be strictly read-only and never create missing cache dirs!
    assert not cache_root.exists()

    buf = io.StringIO()
    render_doctor_table(res_pinned, Console(file=buf, width=160, force_terminal=False))
    rendered = buf.getvalue()
    assert "Verify Executor" in rendered
    assert "Docker Verify Image" in rendered
    assert "digest-pinned" in rendered
    assert "Verify Worktree Root" in rendered
    assert "Extra RO Mounts" in rendered
    assert "Verify Cache Mounts" in rendered

    # 2. Floating image succeeds with resolved image_id and floating-tag warning
    save_config(
        repo,
        ProjectConfig(
            project_name="docker-float",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            verify_executor=VerifyExecutorConfig(
                mode=VerifyExecutorMode.DOCKER_RUN,
                image=FLOATING_IMAGE,
            ),
        ),
    )
    res_float = run_doctor(repo)
    assert res_float.exit_code == 0
    ve_f = res_float.report["verify_executor"]
    assert ve_f["image_present"] is True
    assert ve_f["image_digest_pinned"] is False
    assert ve_f["image_pin_status"] == "floating"
    assert ve_f["image_id"] == "sha256:" + "b" * 64
    assert any("floating" in w.lower() for w in ve_f["warnings"])


def test_doctor_docker_run_failure_modes_and_orca_worktree_root_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Detect missing binary, unreachable daemon, missing image, bad mounts, and Orca note."""
    repo = _init_git_repo(tmp_path / "docker-fail-repo")
    save_config(
        repo,
        ProjectConfig(
            project_name="docker-fail",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            verify_executor=VerifyExecutorConfig(
                mode=VerifyExecutorMode.DOCKER_RUN,
                image=FLOATING_IMAGE,
            ),
        ),
    )

    # 1. Missing docker_bin
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {"verify_executor": {"docker_bin": str(tmp_path / "no-such-docker")}},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    res_missing_bin = run_doctor(repo)
    assert res_missing_bin.exit_code == 1
    assert res_missing_bin.report["verify_executor_ok"] is False
    assert res_missing_bin.report["verify_executor"]["docker_available"] is False

    # 2. Daemon unreachable
    (tmp_path / "dead").mkdir()
    dead_docker = _write_fake_docker(
        tmp_path / "dead",
        version_rc=1,
        version_out="",
        version_err="Cannot connect to the Docker daemon",
    )
    local_overrides_path(repo).write_text(
        yaml.safe_dump({"verify_executor": {"docker_bin": str(dead_docker)}}, sort_keys=False),
        encoding="utf-8",
    )
    res_dead = run_doctor(repo)
    assert res_dead.exit_code == 1
    assert res_dead.report["verify_executor"]["docker_available"] is True
    assert res_dead.report["verify_executor"]["daemon_reachable"] is False

    # 3. Image missing locally + missing worktree_root + missing extra_ro_mounts
    (tmp_path / "noimg").mkdir()
    noimg_docker = _write_fake_docker(tmp_path / "noimg", version_out="28.0.0", inspect_map={})
    missing_wt = tmp_path / "missing-wt-root"
    missing_ro = tmp_path / "missing-ro-dir"
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "worktree_root": str(missing_wt),
                "verify_executor": {
                    "docker_bin": str(noimg_docker),
                    "extra_ro_mounts": [
                        {"host_path": str(missing_ro), "container_path": "/ro/missing"}
                    ],
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    res_noimg = run_doctor(repo)
    assert res_noimg.exit_code == 1
    ve_noimg = res_noimg.report["verify_executor"]
    assert ve_noimg["daemon_reachable"] is True
    assert ve_noimg["image_present"] is False
    assert ve_noimg["worktree_root_ok"] is False
    assert ve_noimg["extra_ro_mounts_ok"] is False
    assert not missing_wt.exists()

    # 4. sandbox == orca + worktree_root explicitly notes Orca ownership vs verify checkouts
    (tmp_path / "orcaok").mkdir()
    ok_docker = _write_fake_docker(
        tmp_path / "orcaok",
        version_out="28.1.0",
        inspect_map={PINNED_IMAGE: (0, PINNED_ID, "")},
    )
    wt_root = tmp_path / "orca-wt-root"
    wt_root.mkdir()
    save_config(
        repo,
        ProjectConfig(
            project_name="orca-docker",
            default_branch="main",
            sandbox=SandboxKind.ORCA,
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            verify_executor=VerifyExecutorConfig(
                mode=VerifyExecutorMode.DOCKER_RUN,
                image=PINNED_IMAGE,
            ),
        ),
    )
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "worktree_root": str(wt_root),
                "verify_executor": {"docker_bin": str(ok_docker)},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    class _FakeOrcaClient(OrcaCLIClient):
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def status(self) -> dict[str, Any]:
            return {"ok": True, "result": {"app": {"running": True}, "runtime": {"state": "ready"}}}

    fake_orca_bin = tmp_path / "orca-ide"
    fake_orca_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_orca_bin.chmod(0o755)
    monkeypatch.setattr("forgecruise.doctor.resolve_orca_cli_bin", lambda _v: str(fake_orca_bin))

    res_orca = run_doctor(repo, orca_client_cls=_FakeOrcaClient)
    assert res_orca.exit_code == 0, res_orca.report
    note = res_orca.report["verify_executor"]["orca_worktree_root_note"]
    assert note is not None
    assert "Orca owns task worktrees" in note
    assert "verification checkouts" in note

    buf = io.StringIO()
    render_doctor_table(res_orca, Console(file=buf, width=160, force_terminal=False))
    rendered = buf.getvalue()
    assert "Worktree Root Scope" in rendered
    assert "Orca owns task worktrees" in rendered

    # 5. docker_exec probes container liveness & mounts in doctor
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "verify_executor": {
                    "mode": "docker_exec",
                    "docker_bin": str(ok_docker),
                    "container": "dev-box",
                    "mount_mappings": [{"host_prefix": str(wt_root), "container_prefix": "/ws"}],
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    res_exec = run_doctor(repo, orca_client_cls=_FakeOrcaClient)
    assert res_exec.exit_code == 1
    assert res_exec.report["verify_executor_ok"] is False
    assert res_exec.report["verify_executor"]["mode"] == "docker_exec"
    assert res_exec.report["verify_executor"]["docker_checked"] is True
    assert res_exec.report["verify_executor"]["container_exists"] is False


def test_doctor_docker_exec_healthy_and_failure_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validate `doctor` checks for `docker_exec`: healthy, stopped, unmapped, RO, and Orca."""
    repo = _init_git_repo(tmp_path / "exec-repo")
    save_config(
        repo,
        ProjectConfig(
            project_name="exec-demo",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
        ),
    )

    mapped_root = tmp_path / "mapped-host"
    mapped_root.mkdir()
    wt_root = mapped_root / "fc-wt"
    wt_root.mkdir()

    def _ctr_json(
        *,
        running: bool = True,
        paused: bool = False,
        status: str = "running",
        rw: bool = True,
        source: str | None = None,
        dest: str = "/workspace",
    ) -> str:
        return json.dumps(
            {
                "Id": "deadbeef1234567890",
                "State": {
                    "Status": status,
                    "Running": running,
                    "Paused": paused,
                    "Restarting": False,
                },
                "Mounts": [
                    {
                        "Type": "bind",
                        "Source": source if source is not None else str(mapped_root),
                        "Destination": dest,
                        "RW": rw,
                    }
                ],
            }
        )

    fake_docker = _write_fake_docker(
        tmp_path,
        version_out="28.2.0",
        container_inspect_map={
            "dev-running": (0, _ctr_json(running=True, rw=True), ""),
            "dev-stopped": (0, _ctr_json(running=False, status="exited"), ""),
            "dev-ro": (0, _ctr_json(running=True, rw=False), ""),
        },
    )

    # 1. Healthy docker_exec (sandbox: git) — strictly read-only, never creates scratch/worktrees
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "worktree_root": str(wt_root),
                "verify_executor": {
                    "mode": "docker_exec",
                    "docker_bin": str(fake_docker),
                    "container": "dev-running",
                    "mount_mappings": [
                        {"host_prefix": str(mapped_root), "container_prefix": "/workspace"}
                    ],
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    res_ok = run_doctor(repo)
    assert res_ok.exit_code == 0, res_ok.report
    assert res_ok.report["ok"] is True
    assert res_ok.report["verify_executor_ok"] is True
    ve_ok = res_ok.report["verify_executor"]
    assert ve_ok["mode"] == "docker_exec"
    assert ve_ok["docker_available"] is True
    assert ve_ok["daemon_reachable"] is True
    assert ve_ok["container_exists"] is True
    assert ve_ok["container_running"] is True
    assert ve_ok["mount_mappings_ok"] is True
    assert ve_ok["verify_scratch_root_mapped"] is True
    assert ve_ok["verify_scratch_root_container_path"] == "/workspace/fc-wt/trial-merge-scratch"
    assert ve_ok["worktrees_dir_mapped"] is True
    assert ve_ok["worktrees_dir_container_path"] == "/workspace/fc-wt/worktrees"
    assert ve_ok["reuse_disabled"] is True
    assert "trusted-container boundary" in ve_ok["trust_boundary_note"].lower()
    assert "disables verification evidence reuse" in ve_ok["trust_boundary_note"].lower()
    # Read-only guarantee: doctor must not create scratch or worktrees subdirs
    assert not (wt_root / "trial-merge-scratch").exists()
    assert not (wt_root / "worktrees").exists()

    buf = io.StringIO()
    render_doctor_table(res_ok, Console(file=buf, width=160, force_terminal=False))
    rendered = buf.getvalue()
    assert "Docker Exec Container" in rendered
    assert "Docker Mount Mappings" in rendered
    assert "Verify Scratch Mapping" in rendered
    assert "Worktree Dir Mapping" in rendered
    assert "Verify Trust Boundary" in rendered

    # 2. Stopped container fails closed
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "worktree_root": str(wt_root),
                "verify_executor": {
                    "mode": "docker_exec",
                    "docker_bin": str(fake_docker),
                    "container": "dev-stopped",
                    "mount_mappings": [
                        {"host_prefix": str(mapped_root), "container_prefix": "/workspace"}
                    ],
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    res_stopped = run_doctor(repo)
    assert res_stopped.exit_code == 1
    ve_stopped = res_stopped.report["verify_executor"]
    assert ve_stopped["container_exists"] is True
    assert ve_stopped["container_running"] is False
    assert "not running" in (ve_stopped["container_error"] or "").lower()

    # 3. Unmapped verify_scratch_root (no worktree_root) fails with actionable worktree_root hint
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "verify_executor": {
                    "mode": "docker_exec",
                    "docker_bin": str(fake_docker),
                    "container": "dev-running",
                    "mount_mappings": [
                        {"host_prefix": str(mapped_root), "container_prefix": "/workspace"}
                    ],
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    res_unmapped = run_doctor(repo)
    assert res_unmapped.exit_code == 1
    ve_unmapped = res_unmapped.report["verify_executor"]
    assert ve_unmapped["container_running"] is True
    assert ve_unmapped["mount_mappings_ok"] is True
    assert ve_unmapped["verify_scratch_root_mapped"] is False
    assert "worktree_root" in (ve_unmapped["verify_scratch_root_error"] or "")
    assert ve_unmapped["worktrees_dir_mapped"] is False
    assert "worktree_root" in (ve_unmapped["worktrees_dir_error"] or "")

    # 4. Read-only live bind mount fails closed with explicit read-only diagnostic
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "worktree_root": str(wt_root),
                "verify_executor": {
                    "mode": "docker_exec",
                    "docker_bin": str(fake_docker),
                    "container": "dev-ro",
                    "mount_mappings": [
                        {"host_prefix": str(mapped_root), "container_prefix": "/workspace"}
                    ],
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    res_ro = run_doctor(repo)
    assert res_ro.exit_code == 1
    ve_ro = res_ro.report["verify_executor"]
    assert ve_ro["mount_mappings_ok"] is False
    assert ve_ro["verify_scratch_root_mapped"] is False
    assert any("read-only" in e.lower() for e in ve_ro["errors"])

    # 5. sandbox == orca checks verify_scratch_root (not worktrees_dir) and reports Orca note
    save_config(
        repo,
        ProjectConfig(
            project_name="exec-orca",
            default_branch="main",
            sandbox=SandboxKind.ORCA,
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
        ),
    )
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "worktree_root": str(wt_root),
                "verify_executor": {
                    "mode": "docker_exec",
                    "docker_bin": str(fake_docker),
                    "container": "dev-running",
                    "mount_mappings": [
                        {"host_prefix": str(mapped_root), "container_prefix": "/workspace"}
                    ],
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    class _FakeOrcaClient2(OrcaCLIClient):
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def status(self) -> dict[str, Any]:
            return {"ok": True, "result": {"app": {"running": True}, "runtime": {"state": "ready"}}}

    fake_orca_bin = tmp_path / "orca-ide-exec"
    fake_orca_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_orca_bin.chmod(0o755)
    monkeypatch.setattr("forgecruise.doctor.resolve_orca_cli_bin", lambda _v: str(fake_orca_bin))

    res_orca = run_doctor(repo, orca_client_cls=_FakeOrcaClient2)
    assert res_orca.exit_code == 0, res_orca.report
    ve_orca = res_orca.report["verify_executor"]
    assert ve_orca["verify_scratch_root_mapped"] is True
    assert ve_orca["worktrees_dir_mapped"] is None
    assert ve_orca["orca_worktree_root_note"] is not None


def test_doctor_submodule_mirror_validation_and_zero_overhead_when_none(
    tmp_path: Path,
) -> None:
    """FEAT-075: `doctor` skips mirrors in `none` mode and validates mirrors when enabled."""
    from forgecruise.config import SubmoduleMode

    repo = _init_git_repo(tmp_path / "sub-doc-repo")
    save_config(
        repo,
        ProjectConfig(
            project_name="sub-doc",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            submodules=SubmoduleMode.NONE,
        ),
    )

    # 1. submodules == none -> zero mirror checks, ok=True
    res_none = run_doctor(repo)
    assert res_none.exit_code == 0
    assert res_none.report["submodules_ok"] is True
    assert res_none.report["submodules"]["mode"] == "none"
    assert res_none.report["submodules"]["checked"] is False

    # 2. submodules == init with valid regular & bare Git mirrors -> ok=True & rendered in Rich
    mirror_reg = _init_git_repo(tmp_path / "mirrors" / "libA")
    mirror_bare = tmp_path / "mirrors" / "libB.git"
    subprocess.run(
        ["git", "clone", "--bare", str(mirror_reg), str(mirror_bare)],
        check=True,
        capture_output=True,
    )
    save_config(
        repo,
        ProjectConfig(
            project_name="sub-doc",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            submodules=SubmoduleMode.INIT,
        ),
    )
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "submodule_mirrors": {
                    "vendor/libA": str(mirror_reg),
                    "vendor/libB": str(mirror_bare),
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    res_ok = run_doctor(repo)
    assert res_ok.exit_code == 0, res_ok.report
    assert res_ok.report["ok"] is True
    assert res_ok.report["submodules_ok"] is True
    sub_ok = res_ok.report["submodules"]
    assert sub_ok["mode"] == "init"
    assert sub_ok["checked"] is True
    assert len(sub_ok["mirrors"]) == 2
    assert all(m["ok"] and m["exists"] and m["is_git_repo"] for m in sub_ok["mirrors"])

    buf_ok = io.StringIO()
    render_doctor_table(res_ok, Console(file=buf_ok, width=160, force_terminal=False))
    rendered_ok = buf_ok.getvalue()
    assert "Submodules" in rendered_ok
    assert "OK (mode=init, mirrors=2 validated)" in rendered_ok

    # 3. Missing directory and non-git directory fail closed in JSON and Rich
    non_git_dir = tmp_path / "mirrors" / "plain-dir"
    non_git_dir.mkdir(parents=True)
    missing_dir = tmp_path / "mirrors" / "does-not-exist"
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "submodule_mirrors": {
                    "vendor/missing": str(missing_dir),
                    "vendor/nongit": str(non_git_dir),
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    res_bad = run_doctor(repo)
    assert res_bad.exit_code == 1
    assert res_bad.report["ok"] is False
    assert res_bad.report["submodules_ok"] is False
    sub_bad = res_bad.report["submodules"]
    assert len(sub_bad["errors"]) == 2
    by_path = {m["path"]: m for m in sub_bad["mirrors"]}
    assert by_path["vendor/missing"]["exists"] is False
    assert by_path["vendor/nongit"]["exists"] is True
    assert by_path["vendor/nongit"]["is_git_repo"] is False

    buf_bad = io.StringIO()
    render_doctor_table(res_bad, Console(file=buf_bad, width=160, force_terminal=False))
    rendered_bad = buf_bad.getvalue()
    assert "Submodules" in rendered_bad
    assert "FAIL" in rendered_bad


def test_doctor_research_disabled_is_zero_overhead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When `research_policy.enabled` is False, doctor skips docs resolution and probes."""
    repo = _init_git_repo(tmp_path / "res-off-repo")
    save_config(
        repo,
        ProjectConfig(
            project_name="res-off",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
        ),
    )

    def _forbid_docs(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(
            "resolve_research_docs_paths must not be called when research_policy.enabled=False"
        )

    monkeypatch.setattr("forgecruise.doctor.resolve_research_docs_paths", _forbid_docs)

    res = run_doctor(repo)
    assert res.exit_code == 0, res.report
    assert res.report["ok"] is True
    assert res.report["research_ok"] is True
    assert res.report["research"]["enabled"] is False
    assert res.report["research"]["checked"] is False

    buf = io.StringIO()
    render_doctor_table(res, Console(file=buf, width=140, force_terminal=False))
    assert "Research Docs Root" not in buf.getvalue()
    assert "Research Backend" not in buf.getvalue()


def test_doctor_research_enabled_healthy_and_fail_closed_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`doctor` validates research bindings, pins, permissions, policy_sha, replay & docs root."""
    import hashlib

    repo = _init_git_repo(tmp_path / "res-on-repo")
    ext_docs = tmp_path / "external-research-docs"
    ext_docs.mkdir(mode=0o755)
    preset = tmp_path / "openevolve-preset.yaml"
    preset_bytes = b"islands: 2\npopulation: 8\n"
    preset.write_bytes(preset_bytes)
    preset.chmod(0o644)
    preset_sha = hashlib.sha256(preset_bytes).hexdigest()

    fake_docker = _write_fake_docker(
        tmp_path,
        version_out="28.2.0",
        inspect_map={
            PINNED_IMAGE: (0, PINNED_ID, ""),
        },
    )

    # 1. Healthy isolated_container setup (autoresearch + openevolve + discovery + docker_run)
    save_config(
        repo,
        ProjectConfig(
            project_name="res-healthy",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            verify_executor=VerifyExecutorConfig(
                mode=VerifyExecutorMode.DOCKER_RUN,
                image=PINNED_IMAGE,
                network="none",
                read_only_rootfs=True,
            ),
            research_policy=ResearchPolicyConfig(
                enabled=True,
                allowed_backends=["autoresearch", "openevolve", "discovery"],
                max_budget=ResearchBudget(wall_seconds=300, trials=20, parallelism=4),
                require_isolated_for_untrusted=True,
            ),
        ),
    )
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "verify_executor": {"docker_bin": str(fake_docker)},
                "research_policy": {
                    "experiments_docs_root": str(ext_docs),
                    "backend_bindings": {
                        "autoresearch": {
                            "isolation_mode": "isolated_container",
                            "image_digest": PINNED_IMAGE,
                        },
                        "openevolve": {
                            "isolation_mode": "isolated_container",
                            "image_digest": PINNED_IMAGE,
                            "resource_limits": {
                                "preset": str(preset),
                                "preset_sha256": preset_sha,
                                "max_workers": 2,
                            },
                        },
                        "discovery": {
                            "isolation_mode": "isolated_container",
                            "image_digest": PINNED_IMAGE,
                        },
                    },
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    res_ok = run_doctor(repo)
    assert res_ok.exit_code == 0, res_ok.report
    assert res_ok.report["ok"] is True
    assert res_ok.report["research_ok"] is True
    research_rep = res_ok.report["research"]
    assert research_rep["checked"] is True
    assert research_rep["docs_paths"]["ok"] is True
    assert research_rep["docs_paths"]["root"] == str(ext_docs)
    by_name = {b["name"]: b for b in research_rep["backends"]}
    assert set(by_name) == {"autoresearch", "openevolve", "discovery"}
    for item in by_name.values():
        assert item["ok"] is True
        assert item["pin_ok"] is True
        assert item["isolation_ok"] is True
        assert item["replay_isolation_ok"] is True
        assert item["policy_digest_ok"] is True
        assert item["permissions_ok"] is True
        assert isinstance(item["policy_sha"], str) and len(item["policy_sha"]) == 64

    buf_ok = io.StringIO()
    render_doctor_table(res_ok, Console(file=buf_ok, width=160, force_terminal=False))
    rendered_ok = buf_ok.getvalue()
    assert "Research Docs Root" in rendered_ok
    assert "Research Backend (autoresearch)" in rendered_ok
    assert "Research Backend (openevolve)" in rendered_ok
    assert "Research Backend (discovery)" in rendered_ok

    tracked = load_config(repo, apply_overrides=False)
    missing_budget = tracked.research_policy.model_copy(update={"max_budget": None})
    save_config(repo, tracked.model_copy(update={"research_policy": missing_budget}))
    no_budget = run_doctor(repo)
    assert no_budget.exit_code == 1
    assert any("max_budget" in err for err in no_budget.report["research"]["errors"])
    buf = io.StringIO()
    render_doctor_table(no_budget, Console(file=buf, width=160, force_terminal=False))
    assert "FAIL (research_policy.max_budget" in buf.getvalue()
    save_config(repo, tracked)

    preset.write_bytes(b"x" * (4 * 1024 * 1024 + 1))
    bad_preset = run_doctor(repo)
    assert bad_preset.exit_code == 1
    assert any("cannot read preset" in err for err in bad_preset.report["research"]["errors"])
    preset.write_bytes(preset_bytes)

    # 2. Active research Spec with stale policy_sha fails closed!
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.save_spec(
        SpecContract(
            id="SPIKE-777",
            slug="stale-policy-sha",
            title="Stale policy digest check",
            kind=SpecKind.SPIKE,
            status=SpecStatus.READY,
            spec_review=True,
            spec_approved=True,
            research=ResearchContract(
                question="Check stale policy_sha",
                backend="autoresearch",
                policy_sha="0" * 64,
                budget=ResearchBudget(wall_seconds=60, trials=4),
                task=OptimizationTask(
                    metric_name="val_bpb",
                    unit="bpb",
                    direction="minimize",
                    min_effect=0.05,
                    evaluation_plan_sha="1" * 64,
                ),
            ),
        )
    )
    res_drift = run_doctor(repo)
    assert res_drift.exit_code == 1
    assert res_drift.report["research_ok"] is False
    ar_drift = next(
        b for b in res_drift.report["research"]["backends"] if b["name"] == "autoresearch"
    )
    assert ar_drift["policy_digest_ok"] is False
    assert any("SPIKE-777" in err for err in ar_drift["errors"])

    # A locally bound backend is still unavailable when excluded by the tracked allowlist.
    restricted = tracked.research_policy.model_copy(update={"allowed_backends": ["discovery"]})
    save_config(repo, tracked.model_copy(update={"research_policy": restricted}))
    disallowed = run_doctor(repo)
    assert disallowed.exit_code == 1
    assert any(
        "SPIKE-777" in err and "allowed_backends" in err
        for err in disallowed.report["research"]["errors"]
    )

    # Also check an active backend absent from both configuration sources.
    current = spec_store.get_spec("SPIKE-777")
    assert current.research is not None
    missing = current.research.model_copy(update={"backend": "unavailable"})
    spec_store.save_spec(current.model_copy(update={"research": missing}))
    unconfigured = run_doctor(repo)
    assert unconfigured.exit_code == 1
    assert unconfigured.report["research_ok"] is False
    unbound = next(
        b for b in unconfigured.report["research"]["backends"] if b["name"] == "unavailable"
    )
    assert not unbound["bound"] and not unbound["allowed"] and not unbound["ok"]

    # Remove spec for remaining failure-mode checks
    (repo / "specs" / "active" / "SPIKE-777-stale-policy-sha" / "spec.md").unlink()

    # 3. World-writable executable & world-writable docs root fail closed
    ww_exe = tmp_path / "ww_runner.sh"
    ww_exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    ww_exe.chmod(0o777)
    ww_docs = tmp_path / "ww-docs"
    ww_docs.mkdir()
    ww_docs.chmod(0o777)

    save_config(
        repo,
        ProjectConfig(
            project_name="res-ww",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            verify_executor=VerifyExecutorConfig(mode=VerifyExecutorMode.HOST),
            research_policy=ResearchPolicyConfig(
                enabled=True,
                allowed_backends=["autoresearch", "missing-backend"],
                max_budget=ResearchBudget(wall_seconds=120, trials=10),
                require_isolated_for_untrusted=False,
            ),
        ),
    )
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "research_policy": {
                    "experiments_docs_root": str(ww_docs),
                    "backend_bindings": {
                        "autoresearch": {
                            "isolation_mode": "trusted_local",
                            "executable": str(ww_exe),
                        },
                    },
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    res_ww = run_doctor(repo)
    assert res_ww.exit_code == 1
    assert res_ww.report["research_ok"] is False
    assert res_ww.report["research"]["docs_paths"]["ok"] is False
    assert "world-writable" in (res_ww.report["research"]["docs_paths"]["error"] or "")
    by_name_ww = {b["name"]: b for b in res_ww.report["research"]["backends"]}
    assert by_name_ww["autoresearch"]["permissions_ok"] is False
    assert by_name_ww["missing-backend"]["bound"] is False
    assert by_name_ww["missing-backend"]["ok"] is False

    buf_ww = io.StringIO()
    render_doctor_table(res_ww, Console(file=buf_ww, width=160, force_terminal=False))
    assert "FAIL" in buf_ww.getvalue()

    # 4. Unisolated replay executor (`host`) paired with `require_isolated_for_untrusted=True` fails
    save_config(
        repo,
        ProjectConfig(
            project_name="res-uniso-replay",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            verify_executor=VerifyExecutorConfig(mode=VerifyExecutorMode.HOST),
            research_policy=ResearchPolicyConfig(
                enabled=True,
                allowed_backends=["autoresearch"],
                max_budget=ResearchBudget(wall_seconds=120, trials=10),
                require_isolated_for_untrusted=True,
            ),
        ),
    )
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "research_policy": {
                    "experiments_docs_root": str(ext_docs),
                    "backend_bindings": {
                        "autoresearch": {
                            "isolation_mode": "isolated_container",
                            "image_digest": PINNED_IMAGE,
                        },
                    },
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("forgecruise.doctor.resolve_docker_bin", lambda _b=None: str(fake_docker))
    res_uniso = run_doctor(repo)
    assert res_uniso.exit_code == 1
    assert res_uniso.report["research_ok"] is False
    ar_uniso = res_uniso.report["research"]["backends"][0]
    assert ar_uniso["replay_isolation_ok"] is False
    assert ar_uniso["ok"] is False
    # Clean up world-writable perms before tmp_path teardown
    ww_exe.chmod(0o755)
    ww_docs.chmod(0o755)

    # 5. Failing build_verify_executor fails closed in doctor (never replay_isolation_ok=True)
    from forgecruise.config import ConfigError

    def _boom_verify_exec(_ctx: Any) -> Any:
        raise ConfigError("simulated verify_executor failure")

    monkeypatch.setattr("forgecruise.doctor.build_verify_executor", _boom_verify_exec)
    res_ve_err = run_doctor(repo)
    assert res_ve_err.exit_code == 1
    assert res_ve_err.report["research_ok"] is False
    ar_ve = res_ve_err.report["research"]["backends"][0]
    assert ar_ve["replay_isolation_ok"] is False
    assert any("simulated verify_executor failure" in e for e in ar_ve["errors"])


def test_doctor_per_slot_cache_mounts_read_only_scope_symlink_and_quarantine_checks(
    tmp_path: Path,
) -> None:
    """FEAT-089: `doctor` checks per_slot mounts read-only and reports scope on ok & error rows."""
    from forgecruise.verify_executors import resolve_cache_mount_host_dir

    repo = _init_git_repo(tmp_path / "doctor-perslot-repo")
    cache_root = tmp_path / "perslot-cache-root"
    fake_docker = _write_fake_docker(
        tmp_path,
        version_out="28.1.0",
        inspect_map={PINNED_IMAGE: (0, PINNED_ID, "")},
    )

    shared_mount = VerifyCacheMount(name="ccache", target="/cache/ccache")
    per_slot_mount = VerifyCacheMount(
        name="cmake-build", target="/cache/build", scope=VerifyCacheMountScope.PER_SLOT
    )
    save_config(
        repo,
        ProjectConfig(
            project_name="cpp-core",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            verify_executor=VerifyExecutorConfig(
                mode=VerifyExecutorMode.DOCKER_RUN,
                image=PINNED_IMAGE,
                cache_mounts=[shared_mount, per_slot_mount],
            ),
        ),
    )
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "verify_cache_dir": str(cache_root),
                "verify_executor": {"docker_bin": str(fake_docker)},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    # 1. Missing cache_root succeeds read-only without creating any directories; reports scope
    res_clean = run_doctor(repo)
    assert res_clean.exit_code == 0, res_clean.report
    assert not cache_root.exists()
    ve_clean = res_clean.report["verify_executor"]
    assert ve_clean["cache_mounts_ok"] is True
    by_name = {row["name"]: row for row in ve_clean["cache_mounts"]}
    assert by_name["ccache"]["scope"] == "shared"
    assert by_name["ccache"]["ok"] is True
    assert by_name["cmake-build"]["scope"] == "per_slot"
    assert by_name["cmake-build"]["ok"] is True
    assert by_name["cmake-build"]["exists"] is False
    assert "/.per-slot/cmake-build/" in by_name["cmake-build"]["host_path"]
    assert by_name["cmake-build"]["host_path"].endswith("/slot-0")

    # Compute exact per_slot slot-0 path without mutating disk
    assert res_clean.ctx is not None
    slot0_path = resolve_cache_mount_host_dir(
        per_slot_mount,
        verify_cache_dir=cache_root,
        state_dir=res_clean.ctx.state_dir,
        workdir="/work",
        create=False,
        slot_id=0,
        project_id=res_clean.ctx.project_id,
    )
    assert not cache_root.exists()

    # 2. Symlinked slot-0 fails closed and reports scope="per_slot" on error row
    slot0_path.parent.mkdir(parents=True)
    outside = tmp_path / "outside-slot"
    outside.mkdir()
    slot0_path.symlink_to(outside)

    res_sym = run_doctor(repo)
    assert res_sym.exit_code == 1
    assert res_sym.report["verify_executor_ok"] is False
    ve_sym = res_sym.report["verify_executor"]
    assert ve_sym["cache_mounts_ok"] is False
    sym_by_name = {row["name"]: row for row in ve_sym["cache_mounts"]}
    assert sym_by_name["ccache"]["scope"] == "shared"
    assert sym_by_name["ccache"]["ok"] is True
    assert sym_by_name["cmake-build"]["scope"] == "per_slot"
    assert sym_by_name["cmake-build"]["ok"] is False
    assert "symlink" in (sym_by_name["cmake-build"]["error"] or "").lower()

    # 3. Non-directory slot-0 fails closed with scope="per_slot"
    slot0_path.unlink()
    slot0_path.write_text("not-a-dir\n", encoding="utf-8")
    res_file = run_doctor(repo)
    assert res_file.exit_code == 1
    file_by_name = {row["name"]: row for row in res_file.report["verify_executor"]["cache_mounts"]}
    assert file_by_name["cmake-build"]["scope"] == "per_slot"
    assert file_by_name["cmake-build"]["ok"] is False
    assert "not a directory" in (file_by_name["cmake-build"]["error"] or "").lower()

    # 4. Lingering .slot-0.quarantined.json marker is surfaced read-only without deleting it
    slot0_path.unlink()
    slot0_path.mkdir()
    marker_path = slot0_path.parent / ".slot-0.quarantined.json"
    marker_path.write_text(
        json.dumps({"container_name": "fc-verify-deadbeef", "nonce": "deadbeef", "slot_id": 0})
        + "\n",
        encoding="utf-8",
    )
    res_quar = run_doctor(repo)
    assert res_quar.exit_code == 1
    quar_by_name = {row["name"]: row for row in res_quar.report["verify_executor"]["cache_mounts"]}
    assert quar_by_name["cmake-build"]["scope"] == "per_slot"
    assert quar_by_name["cmake-build"]["ok"] is False
    assert "fc-verify-deadbeef" in (quar_by_name["cmake-build"]["error"] or "")
    assert "quarantined" in (quar_by_name["cmake-build"]["error"] or "").lower()
    assert marker_path.is_file()


def test_doctor_merge_tree_help_parsing_and_probe_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parse `--merge-base` / `--[no-]merge-base` / missing / unparseable and timeout."""
    git240_help = (
        "usage: git merge-tree [--write-tree] [<options>] <branch1> <branch2>\n"
        "    --write-tree          do a real merge\n"
        "    --[no-]merge-base <commit>\n"
        "                          specify a merge-base for the merge\n"
    )
    plain_flag_help = (
        "usage: git merge-tree [--write-tree] [<options>] <branch1> <branch2>\n"
        "    --merge-base <commit> specify a merge-base\n"
    )
    git238_help = (
        "usage: git merge-tree [--write-tree] [<options>] <branch1> <branch2>\n"
        "    --write-tree          do a real merge\n"
        "    --allow-unrelated-histories\n"
    )

    assert _parse_merge_tree_help_supports_merge_base(git240_help, "") is True
    assert _parse_merge_tree_help_supports_merge_base("", git240_help) is True
    assert _parse_merge_tree_help_supports_merge_base(plain_flag_help, "") is True
    assert _parse_merge_tree_help_supports_merge_base("", plain_flag_help) is True
    assert _parse_merge_tree_help_supports_merge_base(git238_help, "") is False
    assert _parse_merge_tree_help_supports_merge_base("", git238_help) is False
    assert _parse_merge_tree_help_supports_merge_base("", "") is None
    assert _parse_merge_tree_help_supports_merge_base("fatal: unexpected", "") is None

    captured: list[tuple[list[str], Path | None, dict[str, str] | None]] = []

    def _fake_probe_ok(
        argv: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: float | None = None,
    ) -> BoundedSubprocessResult:
        captured.append((list(argv), cwd, dict(env) if env is not None else None))
        return BoundedSubprocessResult(
            returncode=129,
            stdout="",
            stderr=git240_help,
            duration_ms=5,
            timed_out=False,
        )

    monkeypatch.setattr("forgecruise.doctor._run_probe_command", _fake_probe_ok)
    assert _probe_git_merge_tree_merge_base_support("/usr/bin/git", cwd=tmp_path) is True
    assert len(captured) == 1
    argv, cwd, env = captured[0]
    assert argv[:1] == ["/usr/bin/git"]
    assert "core.hooksPath=/dev/null" in argv
    assert argv[-2:] == ["merge-tree", "-h"]
    assert cwd == tmp_path
    assert env is not None and env.get("LC_ALL") == "C"

    def _fake_probe_timeout(
        argv: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: float | None = None,
    ) -> BoundedSubprocessResult:
        return BoundedSubprocessResult(
            returncode=124, stdout="", stderr="", duration_ms=5000, timed_out=True
        )

    monkeypatch.setattr("forgecruise.doctor._run_probe_command", _fake_probe_timeout)
    assert _probe_git_merge_tree_merge_base_support("/usr/bin/git", cwd=tmp_path) is None


def test_doctor_rebase_capability_config_matrix_and_exit_code_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail exit 1 only when rebase is configured and `--merge-base` is confirmed absent."""
    repo = _init_git_repo(tmp_path / "doctor-rebase-repo")

    def _render(res: Any) -> str:
        buf = io.StringIO()
        render_doctor_table(res, Console(file=buf, width=200, force_terminal=False))
        return buf.getvalue()

    # 1. Default non-rebase config + capability False -> non-blocking WARN (exit 0),
    #    even if an active Spec in specs/active/ overrides merge_strategy: rebase (no spec scan).
    save_config(
        repo,
        ProjectConfig(
            project_name="rebase-warn",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
        ),
    )
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="per-spec-rebase",
        title="Per-spec rebase override",
        target_branch="main",
        merge_strategy=MergeStrategy.REBASE,
        allowed_paths=["README.md"],
    )
    monkeypatch.setattr(
        "forgecruise.doctor._probe_git_merge_tree_merge_base_support",
        lambda _git_bin, *, cwd: False,
    )
    res_default = run_doctor(repo)
    assert res_default.exit_code == 0, res_default.report
    assert res_default.report["ok"] is True
    assert res_default.report["git_available"] is True
    assert res_default.report["git_merge_tree_merge_base_supported"] is False
    rendered_default = _render(res_default)
    assert "Git Rebase Support" in rendered_default
    assert "WARN" in rendered_default
    assert "replay time" in rendered_default

    # 2. Disabled promotion rule (`allow_promotion: False`) with `promotion_merge_strategy: rebase`
    #    is skipped -> still non-blocking exit 0.
    save_config(
        repo,
        ProjectConfig(
            project_name="rebase-disabled-promo",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            branch_policies=[
                BranchPolicyRule(
                    branches=["main"],
                    allow_promotion=False,
                    promotion_merge_strategy=MergeStrategy.REBASE,
                )
            ],
        ),
    )
    res_disabled_promo = run_doctor(repo)
    assert res_disabled_promo.exit_code == 0, res_disabled_promo.report
    assert res_disabled_promo.report["git_merge_tree_merge_base_supported"] is False

    # 3. Configured rebase (`default_merge_strategy`, `default_promotion_merge_strategy`,
    #    active `branch_policies`) + capability False -> exit 1 & FAIL row.
    configured_rebase_cfgs = [
        ProjectConfig(
            project_name="rebase-default",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            default_merge_strategy=MergeStrategy.REBASE,
        ),
        ProjectConfig(
            project_name="rebase-promo-default",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            default_promotion_merge_strategy=MergeStrategy.REBASE,
        ),
        ProjectConfig(
            project_name="rebase-policy-ordinary",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            branch_policies=[
                BranchPolicyRule(branches=["feat/*"], merge_strategy=MergeStrategy.REBASE)
            ],
        ),
        ProjectConfig(
            project_name="rebase-policy-promo",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            branch_policies=[
                BranchPolicyRule(
                    branches=["main"],
                    allow_promotion=True,
                    promotion_merge_strategy=MergeStrategy.REBASE,
                )
            ],
        ),
    ]
    for cfg in configured_rebase_cfgs:
        save_config(repo, cfg)
        res_fail = run_doctor(repo)
        assert res_fail.exit_code == 1, (cfg.project_name, res_fail.report)
        assert res_fail.report["ok"] is False
        assert res_fail.report["git_available"] is True
        assert res_fail.report["git_merge_tree_merge_base_supported"] is False
        rendered_fail = _render(res_fail)
        assert "Git Rebase Support" in rendered_fail
        assert "FAIL" in rendered_fail
        assert "Git 2.40+" in rendered_fail

    # 4. Configured rebase + capability None (unknown/timeout) -> non-blocking WARN (exit 0).
    monkeypatch.setattr(
        "forgecruise.doctor._probe_git_merge_tree_merge_base_support",
        lambda _git_bin, *, cwd: None,
    )
    res_unknown = run_doctor(repo)
    assert res_unknown.exit_code == 0, res_unknown.report
    assert res_unknown.report["ok"] is True
    assert res_unknown.report["git_merge_tree_merge_base_supported"] is None
    rendered_unknown = _render(res_unknown)
    assert "Git Rebase Support" in rendered_unknown
    assert "WARN" in rendered_unknown
    assert "replay time" in rendered_unknown

    # 5. Preserve `exit_code == 2` precedence when config is invalid or Git is missing.
    (repo / ".forgecruise" / "config.yaml").write_text(":::invalid-yaml\n", encoding="utf-8")
    monkeypatch.setattr(
        "forgecruise.doctor._probe_git_merge_tree_merge_base_support",
        lambda _git_bin, *, cwd: False,
    )
    res_bad_cfg = run_doctor(repo)
    assert res_bad_cfg.exit_code == 2
    assert res_bad_cfg.report["git_available"] is True


def test_doctor_rebase_capability_independent_of_unsynced_managed_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unsynced managed checkouts still probe `git merge-tree -h` in an existing directory."""
    ws_root = tmp_path / "control-plane"
    ws_root.mkdir()
    save_workspace_config(
        ws_root,
        WorkspaceConfig(
            defaults=ProjectConfig(runner=RunnerKind.MOCK, host=HostKind.LOCAL),
        ),
    )
    save_project_config(
        ws_root / "projects" / "svc",
        ProjectConfig(
            project_name="svc",
            repo_url="https://example.com/org/svc.git",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            default_merge_strategy=MergeStrategy.REBASE,
        ),
    )

    probed_cwds: list[Path] = []
    real_probe = _probe_git_merge_tree_merge_base_support

    def _spy_probe(git_bin: str, *, cwd: Path) -> bool | None:
        probed_cwds.append(cwd)
        return real_probe(git_bin, cwd=cwd)

    monkeypatch.setattr("forgecruise.doctor._probe_git_merge_tree_merge_base_support", _spy_probe)

    res = run_doctor(ws_root, project="svc")
    assert res.ctx is not None
    assert res.ctx.is_managed_checkout is True
    assert not res.ctx.target_repo.exists()
    assert res.report["managed_repo_synced"] is False
    assert len(probed_cwds) == 1
    assert probed_cwds[0].is_dir()
    assert probed_cwds[0] != res.ctx.target_repo
    # On capable Git (2.40+), unsynced managed checkout probes True and stays healthy.
    assert res.report["git_merge_tree_merge_base_supported"] is True
    assert res.exit_code == 0, res.report

    # When capability is confirmed False on an unsynced managed checkout with rebase configured,
    # readiness still fails with exit_code == 1.
    monkeypatch.setattr(
        "forgecruise.doctor._probe_git_merge_tree_merge_base_support",
        lambda _git_bin, *, cwd: False,
    )
    res_unsupported = run_doctor(ws_root, project="svc")
    assert res_unsupported.report["managed_repo_synced"] is False
    assert res_unsupported.report["git_merge_tree_merge_base_supported"] is False
    assert res_unsupported.exit_code == 1
