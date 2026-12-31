"""Contract tests for FEAT-066: worktree_root, VerifyExecutorConfig, HostVerifyExecutor."""

from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest
import yaml
from forgecruise.ade.orca import OrcaCLIClient, OrcaWorktreeSandbox
from forgecruise.config import (
    ConfigError,
    ContainerMountMapping,
    HostReadOnlyMount,
    ProjectConfig,
    VerifyCacheMount,
    VerifyCacheMountScope,
    VerifyExecutorConfig,
    VerifyExecutorMode,
    WorkspaceContext,
    WorkspaceMode,
    deep_merge_config_dicts,
    load_config,
    load_local_overrides,
    load_workspace_config,
    load_workspace_project_context,
    specs_root_path,
)
from forgecruise.engine._converge_stage import run_converge_stage
from forgecruise.engine._planner_rules import has_verified_open_pr_for_resume
from forgecruise.engine._stages import build_same_run_dispatch_proof
from forgecruise.engine.merge_queue import MergeQueue
from forgecruise.engine.reconciler import RunReconciler
from forgecruise.engine.workflow import WorkflowEngine
from forgecruise.factory import EngineFactory, build_sandbox, build_verify_executor
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    PullRequestInfo,
    PullRequestState,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecKind,
    StepKind,
    StepOutcomeCode,
    StepStatus,
    compute_spec_sha,
    utc_now_iso,
)
from forgecruise.ports import VerifyExecutionRequest, VerifyExecutor
from forgecruise.runners.mock import MockRunner, MockScenario
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.verify_executors import (
    DockerExecVerifyExecutor,
    DockerRunVerifyExecutor,
    HostVerifyExecutor,
    config_allows_cross_host_reuse,
    config_allows_same_host_reuse,
    is_digest_pinned_image,
    verify_executor_config_fingerprint,
)
from forgecruise.workspace import BoundedSubprocessResult, GitWorktreeSandbox, WorkspaceError
from pydantic import ValidationError

PINNED_DIGEST = "a" * 64
PINNED_IMAGE = f"ghcr.io/example/ci-base@sha256:{PINNED_DIGEST}"
FLOATING_IMAGE = "python:3.12-slim"


def test_host_verify_positional_stop_event_cancels_before_launch(tmp_path: Path) -> None:
    stop = threading.Event()
    stop.set()
    request = VerifyExecutionRequest(tmp_path, "true", {}, 60, stop)
    assert request.idle_timeout_sec is None
    assert HostVerifyExecutor().execute(request).cancelled


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


class _FakeContainerVerifyExecutor:
    """In-memory `VerifyExecutor` test double enforcing clean detached checkouts."""

    def __init__(
        self,
        config: VerifyExecutorConfig,
        *,
        runtime_id: str | None = None,
        tamper_tracked_file: str | None = None,
        exit_code: int = 0,
    ) -> None:
        self._config = config
        self._runtime_id = runtime_id
        self.tamper_tracked_file = tamper_tracked_file
        self.exit_code = exit_code
        self.requests: list[VerifyExecutionRequest] = []

    @property
    def mode(self) -> VerifyExecutorMode:
        return self._config.mode

    @property
    def requires_clean_detached_checkout(self) -> bool:
        return self._config.mode != VerifyExecutorMode.HOST

    def execute(self, request: VerifyExecutionRequest) -> BoundedSubprocessResult:
        self.requests.append(request)
        if self.tamper_tracked_file is not None:
            target = request.checkout_path / self.tamper_tracked_file
            target.write_text("# tampered inside container\n", encoding="utf-8")
        return BoundedSubprocessResult(
            returncode=self.exit_code,
            stdout=f"executed:{request.verify_cmd}\n",
            stderr="",
            duration_ms=5,
        )

    def config_fingerprint(self) -> str:
        return verify_executor_config_fingerprint(self._config)

    def runtime_identity(self) -> str | None:
        return self._runtime_id

    def allows_same_host_reuse(self) -> bool:
        return config_allows_same_host_reuse(self._config, runtime_identity=self._runtime_id)

    def allows_cross_host_reuse(self) -> bool:
        return config_allows_cross_host_reuse(self._config)


def _setup_multi_project_workspace(
    tmp_path: Path,
    *,
    ws_yaml: dict[str, Any],
    proj_yaml: dict[str, Any],
    local_yaml: dict[str, Any] | None = None,
    project_id: str = "app",
) -> tuple[Path, Path]:
    ws_root = tmp_path / "ws"
    repo_dir = tmp_path / "repos" / project_id
    repo_dir.mkdir(parents=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Test")
    _git(repo_dir, "config", "user.email", "test@example.com")
    (repo_dir / "README.md").write_text("hi\n", encoding="utf-8")
    _git(repo_dir, "add", "README.md")
    _git(repo_dir, "commit", "-m", "init")

    (ws_root / ".forgecruise").mkdir(parents=True)
    (ws_root / ".forgecruise" / "workspace.yaml").write_text(
        yaml.safe_dump(ws_yaml, sort_keys=False), encoding="utf-8"
    )
    proj_dir = ws_root / "projects" / project_id
    proj_dir.mkdir(parents=True)
    merged_proj = {"repo_path": str(repo_dir), **proj_yaml}
    (proj_dir / "config.yaml").write_text(
        yaml.safe_dump(merged_proj, sort_keys=False), encoding="utf-8"
    )
    if local_yaml is not None:
        (ws_root / ".forgecruise" / "local.yaml").write_text(
            yaml.safe_dump(local_yaml, sort_keys=False), encoding="utf-8"
        )
    return ws_root, repo_dir


# ---------------------------------------------------------------------------
# 1. Recursive local-only rejection & trust-split VerifyExecutorConfig validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_block",
    [
        {"worktree_root": "/var/tmp/fc-wt"},
        {"verify_executor": {"mode": "docker_exec"}},
        {"verify_executor": {"mode": "docker_run", "image": FLOATING_IMAGE, "container": "dev1"}},
        {
            "verify_executor": {
                "mode": "docker_run",
                "image": FLOATING_IMAGE,
                "mount_mappings": [{"host_prefix": "/opt/a", "container_prefix": "/ws"}],
            }
        },
        {
            "verify_executor": {
                "mode": "docker_run",
                "image": FLOATING_IMAGE,
                "extra_ro_mounts": [{"host_path": "/opt/ro", "container_path": "/ro"}],
            }
        },
        {
            "verify_executor": {
                "mode": "docker_run",
                "image": FLOATING_IMAGE,
                "docker_bin": "/usr/bin/docker",
            }
        },
        {"verify_executor": {"mode": "docker_run", "image": FLOATING_IMAGE, "user": "1000:1000"}},
    ],
)
def test_recursive_local_only_rejection_across_all_tracked_configs(
    tmp_path: Path, bad_block: dict[str, Any]
) -> None:
    """Reject `worktree_root` and local-only `verify_executor` fields in all tracked YAML files."""
    # 1. Single-repo .forgecruise/config.yaml
    single_repo = tmp_path / "single"
    (single_repo / ".forgecruise").mkdir(parents=True)
    (single_repo / ".forgecruise" / "config.yaml").write_text(
        yaml.safe_dump({"project_name": "demo", **bad_block}, sort_keys=False),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="Local-only"):
        load_config(single_repo)

    # 2. Multi-project workspace.yaml (flat)
    ws_flat = tmp_path / "ws_flat"
    (ws_flat / ".forgecruise").mkdir(parents=True)
    (ws_flat / ".forgecruise" / "workspace.yaml").write_text(
        yaml.safe_dump({"projects_dir": "projects", **bad_block}, sort_keys=False),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="Local-only"):
        load_workspace_config(ws_flat)

    # 3. Multi-project workspace.yaml (defaults block)
    ws_defaults = tmp_path / "ws_defaults"
    (ws_defaults / ".forgecruise").mkdir(parents=True)
    (ws_defaults / ".forgecruise" / "workspace.yaml").write_text(
        yaml.safe_dump({"projects_dir": "projects", "defaults": bad_block}, sort_keys=False),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="Local-only"):
        load_workspace_config(ws_defaults)

    # 4. Multi-project projects/<id>/config.yaml
    ws_proj, _ = _setup_multi_project_workspace(
        tmp_path / "ws_proj",
        ws_yaml={"projects_dir": "projects"},
        proj_yaml=bad_block,
    )
    with pytest.raises(ConfigError, match="Local-only"):
        load_workspace_project_context(ws_proj, "app")


@pytest.mark.parametrize(
    "bad_ve",
    [
        {"mode": "docker_run", "image": FLOATING_IMAGE, "privileged": True},
        {"mode": "docker_run", "image": FLOATING_IMAGE, "cap_add": ["SYS_ADMIN"]},
        {"mode": "docker_run", "image": FLOATING_IMAGE, "device": ["/dev/dri"]},
        {"mode": "docker_run", "image": FLOATING_IMAGE, "network": "host"},
        {"mode": "docker_run", "image": FLOATING_IMAGE, "pid": "host"},
        {"mode": "docker_run", "image": FLOATING_IMAGE, "extra_docker_args": ["--privileged"]},
        {"mode": "docker_run", "image": "-bad-image"},
        {"mode": "docker_run", "image": "python 3.12"},
        {"mode": "docker_run", "image": "python:3.12\n--privileged"},
        {"mode": "docker_run", "image": FLOATING_IMAGE, "workdir": "/etc"},
        {"mode": "docker_run", "image": FLOATING_IMAGE, "workdir": "relative/work"},
        {
            "mode": "docker_run",
            "image": FLOATING_IMAGE,
            "cache_mounts": [{"name": "pip", "target": "/work/pip"}],
        },
        {
            "mode": "docker_run",
            "image": FLOATING_IMAGE,
            "cache_mounts": [{"name": "pip", "target": "/var/run/docker.sock"}],
        },
        {
            "mode": "docker_run",
            "image": FLOATING_IMAGE,
            "cache_mounts": [{"name": "../bad", "target": "/cache/pip"}],
        },
        {
            "mode": "docker_run",
            "image": FLOATING_IMAGE,
            "extra_ro_mounts": [{"host_path": "/var/run/docker.sock", "container_path": "/ro"}],
        },
        {"mode": "docker_run", "image": FLOATING_IMAGE, "shell": "sh"},
        {"mode": "docker_run", "image": FLOATING_IMAGE, "entrypoint_prefix": ["relative_bin"]},
        {"mode": "docker_run", "image": FLOATING_IMAGE, "user": "root"},
        {"mode": "docker_run", "image": FLOATING_IMAGE, "tmpfs_size_mb": 16},
        {"mode": "docker_run", "image": FLOATING_IMAGE, "tmpfs_size_mb": True},
        {"mode": "docker_run", "image": FLOATING_IMAGE, "shm_size_mb": 32},
        # Mode completeness & cross-mode leaks
        {"mode": "docker_run"},
        {"mode": "docker_run", "image": FLOATING_IMAGE, "container": "dev"},
        {
            "mode": "docker_run",
            "image": FLOATING_IMAGE,
            "mount_mappings": [{"host_prefix": "/opt/wt", "container_prefix": "/ws"}],
        },
        {"mode": "docker_exec"},
        {"mode": "docker_exec", "container": "dev"},
        {
            "mode": "docker_exec",
            "container": "-bad",
            "mount_mappings": [{"host_prefix": "/opt/wt", "container_prefix": "/ws"}],
        },
        {
            "mode": "docker_exec",
            "container": "dev",
            "mount_mappings": [{"host_prefix": "/opt/wt", "container_prefix": "/ws"}],
            "image": FLOATING_IMAGE,
        },
        {
            "mode": "docker_exec",
            "container": "dev",
            "mount_mappings": [{"host_prefix": "/opt/wt", "container_prefix": "/ws"}],
            "network": "none",
        },
        {"mode": "host", "image": FLOATING_IMAGE},
        {"mode": "host", "user": "1000:1000"},
    ],
)
def test_verify_executor_config_validation_rejects_unsafe_and_incomplete_configs(
    bad_ve: dict[str, Any],
) -> None:
    with pytest.raises((ValidationError, ConfigError)):
        VerifyExecutorConfig.model_validate(bad_ve)


# ---------------------------------------------------------------------------
# 2. Layering, partial overlays, and cross-layer mode-switch replacement
# ---------------------------------------------------------------------------


def test_verify_executor_layering_partial_overlays_and_mode_switch_replacement(
    tmp_path: Path,
) -> None:
    """Partial workspace/local overlays merge cleanly, and mode switches replace without leaking."""
    # A. Workspace defaults sets partial docker_run without image; project supplies image;
    #    local.yaml supplies user + extra_ro_mounts without repeating mode/image.
    ws_root, _ = _setup_multi_project_workspace(
        tmp_path / "case_a",
        ws_yaml={
            "projects_dir": "projects",
            "defaults": {
                "verify_executor": {
                    "mode": "docker_run",
                    "network": "none",
                    "cache_mounts": [{"name": "pip", "target": "/cache/pip"}],
                }
            },
        },
        proj_yaml={"verify_executor": {"image": PINNED_IMAGE}},
        local_yaml={
            "verify_executor": {
                "user": "1000:1000",
                "extra_ro_mounts": [{"host_path": "/opt/certs", "container_path": "/ro/certs"}],
            }
        },
    )
    ws_cfg = load_workspace_config(ws_root)
    assert ws_cfg.defaults.verify_executor.mode == VerifyExecutorMode.DOCKER_RUN
    assert ws_cfg.defaults.verify_executor.image is None

    local_cfg = load_local_overrides(ws_root)
    assert local_cfg.overrides["verify_executor"]["user"] == "1000:1000"

    ctx_a = load_workspace_project_context(ws_root, "app")
    ve_a = ctx_a.config.verify_executor
    assert ve_a.mode == VerifyExecutorMode.DOCKER_RUN
    assert ve_a.image == PINNED_IMAGE
    assert ve_a.network == "none"
    assert ve_a.user == "1000:1000"
    assert len(ve_a.cache_mounts) == 1 and ve_a.cache_mounts[0].name == "pip"
    assert len(ve_a.extra_ro_mounts) == 1 and ve_a.extra_ro_mounts[0].container_path == "/ro/certs"

    # B. Mode switch: docker_run -> docker_exec in local.yaml replaces docker_run keys cleanly
    ws_b, _ = _setup_multi_project_workspace(
        tmp_path / "case_b",
        ws_yaml={"projects_dir": "projects"},
        proj_yaml={
            "verify_executor": {
                "mode": "docker_run",
                "image": FLOATING_IMAGE,
                "network": "bridge",
                "cache_mounts": [{"name": "pip", "target": "/cache/pip"}],
            }
        },
        local_yaml={
            "verify_executor": {
                "mode": "docker_exec",
                "container": "dev-box",
                "mount_mappings": [{"host_prefix": "/opt/wt", "container_prefix": "/ws"}],
                "user": "1000:1000",
            }
        },
    )
    ctx_b = load_workspace_project_context(ws_b, "app")
    ve_b = ctx_b.config.verify_executor
    assert ve_b.mode == VerifyExecutorMode.DOCKER_EXEC
    assert ve_b.container == "dev-box"
    assert ve_b.image is None
    assert ve_b.cache_mounts == []

    # C. Mode switch: docker_run -> host in local.yaml replaces cleanly without leaking image
    ws_c, _ = _setup_multi_project_workspace(
        tmp_path / "case_c",
        ws_yaml={"projects_dir": "projects"},
        proj_yaml={"verify_executor": {"mode": "docker_run", "image": FLOATING_IMAGE}},
        local_yaml={"verify_executor": {"mode": "host"}},
    )
    ctx_c = load_workspace_project_context(ws_c, "app")
    assert ctx_c.config.verify_executor.mode == VerifyExecutorMode.HOST
    assert ctx_c.config.verify_executor.image is None

    # D. Incomplete merged config (workspace partial docker_run without image) fails post-merge
    ws_d, _ = _setup_multi_project_workspace(
        tmp_path / "case_d",
        ws_yaml={
            "projects_dir": "projects",
            "defaults": {"verify_executor": {"mode": "docker_run", "network": "none"}},
        },
        proj_yaml={},
    )
    with pytest.raises(ConfigError, match="requires `image`"):
        load_workspace_project_context(ws_d, "app")

    # E. Direct deep_merge_config_dicts mode switch semantics
    merged = deep_merge_config_dicts(
        {"verify_executor": {"mode": "docker_run", "image": FLOATING_IMAGE, "network": "bridge"}},
        {"verify_executor": {"mode": "host"}},
    )
    assert merged["verify_executor"] == {"mode": "host"}


# ---------------------------------------------------------------------------
# 3. worktree_root validation, namespacing, verify_scratch_root, Orca & cleanup
# ---------------------------------------------------------------------------


def test_worktree_root_validation_and_multi_project_namespacing(tmp_path: Path) -> None:
    """Validate worktree_root rejection vectors and global vs per-project namespacing."""
    global_wt = tmp_path / "wt-global"
    proj_wt = tmp_path / "wt-proj-override"
    ws_root, repo_dir = _setup_multi_project_workspace(
        tmp_path / "ws_ns",
        ws_yaml={"projects_dir": "projects"},
        proj_yaml={},
        local_yaml={
            "worktree_root": str(global_wt),
            "projects": {"beta": {"worktree_root": str(proj_wt)}},
        },
        project_id="alpha",
    )
    # Add second project `beta`
    beta_repo = tmp_path / "ws_ns" / "repos" / "beta"
    beta_repo.mkdir(parents=True)
    _git(beta_repo, "init", "-b", "main")
    beta_dir = ws_root / "projects" / "beta"
    beta_dir.mkdir(parents=True)
    (beta_dir / "config.yaml").write_text(
        yaml.safe_dump({"repo_path": str(beta_repo)}, sort_keys=False), encoding="utf-8"
    )

    ctx_alpha = load_workspace_project_context(ws_root, "alpha")
    assert ctx_alpha.worktrees_dir == global_wt / "alpha" / "worktrees"
    assert ctx_alpha.verify_scratch_root == global_wt / "alpha" / "trial-merge-scratch"
    assert ctx_alpha.resolved_verify_scratch_root == global_wt / "alpha" / "trial-merge-scratch"

    ctx_beta = load_workspace_project_context(ws_root, "beta")
    assert ctx_beta.worktrees_dir == proj_wt / "worktrees"
    assert ctx_beta.verify_scratch_root == proj_wt / "trial-merge-scratch"

    # Reject symlinks, system roots, relative paths, traversal, control chars, NUL
    link_wt = tmp_path / "wt-link"
    link_wt.symlink_to(tmp_path / "wt-target")
    for bad_root in (
        "relative/wt",
        "/tmp/../etc/wt",
        "/tmp/bad\x00path",
        "/tmp/bad\npath",
        "/",
        "/tmp",
        "/var",
        "/etc",
        str(link_wt),
        str(link_wt / "child"),
    ):
        ws_bad, _ = _setup_multi_project_workspace(
            tmp_path / f"bad_{abs(hash(bad_root)) % 100000}",
            ws_yaml={"projects_dir": "projects"},
            proj_yaml={},
            local_yaml={"worktree_root": bad_root},
        )
        with pytest.raises(ConfigError):
            load_workspace_project_context(ws_bad, "app")

    # Reject symlinked or non-directory derived per-project wt_base and subdirs (f3 regression)
    sym_global = tmp_path / "sym-global-wt"
    sym_global.mkdir()
    (sym_global / "alpha").symlink_to("/etc")
    (ws_root / ".forgecruise" / "local.yaml").write_text(
        yaml.safe_dump({"worktree_root": str(sym_global)}, sort_keys=False),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="symlink"):
        load_workspace_project_context(ws_root, "alpha")

    sym_sub_global = tmp_path / "sym-sub-wt"
    (sym_sub_global / "alpha").mkdir(parents=True)
    (sym_sub_global / "alpha" / "worktrees").symlink_to(tmp_path / "external-target")
    (ws_root / ".forgecruise" / "local.yaml").write_text(
        yaml.safe_dump({"worktree_root": str(sym_sub_global)}, sort_keys=False),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="symlink"):
        load_workspace_project_context(ws_root, "alpha")

    file_scratch_global = tmp_path / "file-scratch-wt"
    (file_scratch_global / "alpha").mkdir(parents=True)
    (file_scratch_global / "alpha" / "trial-merge-scratch").write_text(
        "not-a-dir", encoding="utf-8"
    )
    (ws_root / ".forgecruise" / "local.yaml").write_text(
        yaml.safe_dump({"worktree_root": str(file_scratch_global)}, sort_keys=False),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="not a directory"):
        load_workspace_project_context(ws_root, "alpha")

    # Reject overlap with target_repo, git_common_dir, and specs_root
    specs_dir = ws_root / "projects" / "alpha" / "specs"
    specs_dir.mkdir(parents=True, exist_ok=True)
    for overlap_path in (
        repo_dir,
        repo_dir / "nested",
        repo_dir.parent,  # contains target_repo
        repo_dir / ".git",
        specs_dir,
        specs_dir / "sub",
    ):
        (ws_root / ".forgecruise" / "local.yaml").write_text(
            yaml.safe_dump({"worktree_root": str(overlap_path)}, sort_keys=False),
            encoding="utf-8",
        )
        with pytest.raises(ConfigError, match="overlaps or contains"):
            load_workspace_project_context(ws_root, "alpha")


def test_workspace_context_backward_compat_and_factory_wiring(tmp_path: Path) -> None:
    """`WorkspaceContext` defaults `verify_scratch_root`; factory fails closed on docker modes."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    state_dir = repo / ".forgecruise" / "state"
    wt_dir = state_dir / "worktrees"

    ctx = WorkspaceContext(
        mode=WorkspaceMode.SINGLE_REPO,
        workspace_root=repo,
        control_root=repo,
        config=ProjectConfig(),
        specs_root=repo / "specs",
        lessons_dir=repo / "specs" / "lessons",
        state_dir=state_dir,
        runtime_db=state_dir / "runtime.db",
        worktrees_dir=wt_dir,
        target_repo=repo,
    )
    assert ctx.verify_scratch_root is None
    assert ctx.resolved_verify_scratch_root == state_dir / "trial-merge-scratch"
    executor = build_verify_executor(ctx)
    assert isinstance(executor, HostVerifyExecutor)
    assert isinstance(executor, VerifyExecutor)
    sb = build_sandbox(ctx)
    assert isinstance(sb, GitWorktreeSandbox)
    assert sb.verify_scratch_root == state_dir / "trial-merge-scratch"
    assert isinstance(sb.verify_executor, HostVerifyExecutor)

    # docker_run wires DockerRunVerifyExecutor; docker_exec wires DockerExecVerifyExecutor
    ctx_run = ctx.model_copy(
        update={
            "config": ProjectConfig(
                verify_executor=VerifyExecutorConfig(
                    mode=VerifyExecutorMode.DOCKER_RUN, image=PINNED_IMAGE
                )
            )
        }
    )
    run_executor = EngineFactory.build_verify_executor(ctx_run)
    assert isinstance(run_executor, DockerRunVerifyExecutor)
    assert isinstance(run_executor, VerifyExecutor)
    assert run_executor.requires_clean_detached_checkout is True
    run_sb = build_sandbox(ctx_run)
    assert isinstance(run_sb, GitWorktreeSandbox)
    assert isinstance(run_sb.verify_executor, DockerRunVerifyExecutor)

    ctx_exec = ctx.model_copy(
        update={
            "config": ProjectConfig(
                verify_executor=VerifyExecutorConfig(
                    mode=VerifyExecutorMode.DOCKER_EXEC,
                    container="dev",
                    mount_mappings=[
                        ContainerMountMapping(host_prefix="/opt/wt", container_prefix="/ws")
                    ],
                )
            )
        }
    )
    exec_executor = EngineFactory.build_verify_executor(ctx_exec)
    assert isinstance(exec_executor, DockerExecVerifyExecutor)
    assert isinstance(exec_executor, VerifyExecutor)
    assert exec_executor.requires_clean_detached_checkout is True
    assert exec_executor.runtime_identity() is None
    assert exec_executor.allows_same_host_reuse() is False
    assert exec_executor.allows_cross_host_reuse() is False
    exec_sb = build_sandbox(ctx_exec)
    assert isinstance(exec_sb, GitWorktreeSandbox)
    assert isinstance(exec_sb.verify_executor, DockerExecVerifyExecutor)


def test_verify_scratch_root_placement_and_orca_separation(temp_repo: Path, tmp_path: Path) -> None:
    """`verify_scratch_root` governs ephemeral checkouts for both Git and Orca sandboxes."""
    custom_root = tmp_path / "custom-wt-root"
    wt_root = custom_root / "worktrees"
    scratch_root = custom_root / "trial-merge-scratch"

    # 1. GitWorktreeSandbox places both task worktrees and scratch checkouts under custom_root
    git_sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        worktrees_root=wt_root,
        verify_scratch_root=scratch_root,
    )
    wt, _ = git_sb.prepare_worktree("FEAT-066", "fc/FEAT-066-loc", "main")
    try:
        assert wt.parent == wt_root
        head = git_sb.get_head_sha(wt)
        with git_sb._verification_checkout(head) as checkout:
            assert checkout.parent == scratch_root
            pointer = checkout / ".git"
            stash = tmp_path / "stashed-pointer"
            pointer.rename(stash)
            try:
                _git(temp_repo, "worktree", "prune", "--expire", "now")
            finally:
                stash.rename(pointer)
            assert _git(checkout, "rev-parse", "HEAD") == head
            assert git_sb._is_ephemeral_verification_checkout(checkout) is True
            assert git_sb._is_ephemeral_verification_checkout(wt) is False
    finally:
        git_sb.cleanup_worktree(wt)

    # 2. OrcaWorktreeSandbox keeps Orca task ownership while using custom verify_scratch_root
    orca_wt_dir = tmp_path / "orca-owned-wt" / "FEAT-066"
    orca_wt_dir.parent.mkdir(parents=True)
    _git(temp_repo, "worktree", "add", "-b", "fc/FEAT-066-orca", str(orca_wt_dir), "main")

    orca_calls: list[list[str]] = []

    def fake_orca(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        orca_calls.append(list(argv))
        sub = argv[1:3]
        if sub == ["repo", "list"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "result": {"repos": [{"id": "repo-1", "path": str(temp_repo.resolve())}]},
                    }
                ),
                stderr="",
            )
        if sub == ["worktree", "show"]:
            return subprocess.CompletedProcess(
                argv,
                1,
                stdout=json.dumps(
                    {"ok": False, "error": {"code": "selector_not_found", "message": "not found"}}
                ),
                stderr="",
            )
        raise AssertionError(f"Unexpected Orca CLI call: {argv}")

    client = OrcaCLIClient(
        cli_bin="orca-ide",
        runner_fn=fake_orca,
        platform="linux",
        which_fn=lambda name: f"/opt/orca/bin/{name}",
        max_retries=0,
    )
    orca_sb = OrcaWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        client=client,
        worktrees_root=wt_root,
        verify_scratch_root=scratch_root,
    )
    head_orca = orca_sb.get_head_sha(orca_wt_dir)
    with orca_sb._verification_checkout(head_orca) as orca_scratch:
        assert orca_scratch.parent == scratch_root
        assert orca_sb._is_ephemeral_verification_checkout(orca_scratch) is True
        assert orca_sb._is_ephemeral_verification_checkout(orca_wt_dir) is False

    # 3. Orca cleanup_worktree preserves unregistered paths WITHOUT calling `orca worktree rm`
    unregistered = tmp_path / "unregistered-precious"
    unregistered.mkdir()
    (unregistered / "keep.txt").write_text("safe\n", encoding="utf-8")
    orca_calls.clear()
    orca_sb.cleanup_worktree(unregistered)
    assert (unregistered / "keep.txt").is_file()
    assert orca_calls == []

    # Registered worktree cleans up cleanly
    orca_sb.cleanup_worktree(orca_wt_dir)
    assert not orca_wt_dir.exists()


def test_persisted_worktree_cleanup_across_worktree_root_changes_is_registered_only(
    temp_repo: Path, tmp_path: Path, runtime_store: RuntimeStore
) -> None:
    """Changing `worktree_root` cleans registered prior worktrees and keeps unregistered paths."""
    old_root = tmp_path / "old-wt-root" / "worktrees"
    new_root = tmp_path / "new-wt-root" / "worktrees"

    old_sb = GitWorktreeSandbox(temp_repo, protected_paths=[], worktrees_root=old_root)
    old_wt, base_sha = old_sb.prepare_worktree("FIX-090", "fc/FIX-090-prior", "main")
    assert old_wt.is_dir() and old_wt.parent == old_root

    new_sb = GitWorktreeSandbox(temp_repo, protected_paths=[], worktrees_root=new_root)
    assert new_sb.is_registered_worktree(old_wt) is True

    # Unregistered dir is preserved by cleanup_worktree, reconciler, merge_queue, retry, and abort
    unreg_dir = tmp_path / "unregistered-data"
    unreg_dir.mkdir()
    (unreg_dir / "important.txt").write_text("do not delete\n", encoding="utf-8")
    assert new_sb.is_registered_worktree(unreg_dir) is False
    new_sb.cleanup_worktree(unreg_dir)
    assert (unreg_dir / "important.txt").is_file()

    # Reconciler cleans registered prior-root worktree on pre-PR crash recovery
    spec_store = FilesystemSpecStore(
        specs_root_path(temp_repo, load_config(temp_repo)), repo_root=temp_repo
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX, slug="prior-root", title="Prior root", allowed_paths=["app/"]
    )
    spec_store.mark_ready(spec.id)
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=ProjectConfig(),
        spec_store=spec_store,
        store=runtime_store,
        sandbox=new_sb,
        runner=MockRunner(),
        host=LocalGitAdapter(temp_repo, runtime_store),
    )
    interrupted_run = runtime_store.create_run(
        RunRecord(
            id="run-old-wt",
            spec_id=spec.id,
            branch_name="fc/FIX-090-prior",
            target_branch="main",
            phase=RunPhase.CODING,
            stage=RunStage.FULL,
            worktree_path=str(old_wt),
            base_sha=base_sha,
            started_at=utc_now_iso(),
            updated_at=utc_now_iso(),
        )
    )
    recovered = RunReconciler(engine.runtime).reconcile_interrupted_runs()
    assert [r.id for r in recovered] == [interrupted_run.id]
    assert not old_wt.exists()

    # Reconciler & MergeQueue refuse to delete an unregistered persisted worktree_path
    spec2 = spec_store.create_spec(
        kind=SpecKind.FIX, slug="unreg-root", title="Unreg root", allowed_paths=["app/"]
    )
    spec_store.mark_ready(spec2.id)
    runtime_store.create_run(
        RunRecord(
            id="run-unreg-wt",
            spec_id=spec2.id,
            branch_name="fc/FIX-091-unreg",
            target_branch="main",
            phase=RunPhase.CODING,
            stage=RunStage.FULL,
            worktree_path=str(unreg_dir),
            base_sha=base_sha,
            started_at=utc_now_iso(),
            updated_at=utc_now_iso(),
        )
    )
    RunReconciler(engine.runtime).reconcile_interrupted_runs()
    MergeQueue(engine.runtime)._cleanup_active_worktrees(spec2.id, unreg_dir)
    assert (unreg_dir / "important.txt").is_file()

    # Lifecycle callers (record_external_merge, retry_spec, abort_spec) succeed on unregistered
    # persisted worktree_path without deleting the directory (f2 regression)
    spec3 = spec_store.create_spec(
        kind=SpecKind.FIX, slug="unreg-ext-merge", title="Unreg ext merge", allowed_paths=["app/"]
    )
    spec_store.mark_ready(spec3.id)
    ext_run = runtime_store.create_run(
        RunRecord(
            id="run-unreg-ext-merge",
            spec_id=spec3.id,
            branch_name=f"fc/{spec3.id}-{spec3.slug}",
            target_branch="main",
            phase=RunPhase.NEEDS_HUMAN,
            stage=RunStage.CONVERGE,
            worktree_path=str(unreg_dir),
            base_sha=base_sha,
            head_sha=base_sha,
            pr_number=77,
            started_at=utc_now_iso(),
            updated_at=utc_now_iso(),
        )
    )
    merged_pr = PullRequestInfo(
        number=77,
        url="https://example.invalid/pr/77",
        state=PullRequestState.MERGED,
        branch_name=ext_run.branch_name,
        target_branch="main",
        head_sha=base_sha,
        merge_sha=base_sha,
        approved=True,
    )
    merged_rec = MergeQueue(engine.runtime).record_external_merge(spec3, ext_run, merged_pr)
    assert merged_rec.phase == RunPhase.MERGED
    assert (unreg_dir / "important.txt").is_file()

    spec4 = spec_store.create_spec(
        kind=SpecKind.FIX, slug="unreg-retry", title="Unreg retry", allowed_paths=["app/"]
    )
    spec_store.mark_ready(spec4.id)
    runtime_store.create_run(
        RunRecord(
            id="run-unreg-retry",
            spec_id=spec4.id,
            branch_name=f"fc/{spec4.id}-{spec4.slug}",
            target_branch="main",
            phase=RunPhase.NEEDS_HUMAN,
            stage=RunStage.FULL,
            worktree_path=str(unreg_dir),
            base_sha=base_sha,
            started_at=utc_now_iso(),
            updated_at=utc_now_iso(),
        )
    )
    retried = engine.retry_spec(spec4.id)
    assert retried.status.value == "ready"
    assert (unreg_dir / "important.txt").is_file()

    spec5 = spec_store.create_spec(
        kind=SpecKind.FIX, slug="unreg-abort", title="Unreg abort", allowed_paths=["app/"]
    )
    spec_store.mark_ready(spec5.id)
    runtime_store.create_run(
        RunRecord(
            id="run-unreg-abort",
            spec_id=spec5.id,
            branch_name=f"fc/{spec5.id}-{spec5.slug}",
            target_branch="main",
            phase=RunPhase.NEEDS_HUMAN,
            stage=RunStage.FULL,
            worktree_path=str(unreg_dir),
            base_sha=base_sha,
            started_at=utc_now_iso(),
            updated_at=utc_now_iso(),
        )
    )
    aborted = engine.abort_spec(spec5.id)
    assert aborted.status.value == "closed"
    assert (unreg_dir / "important.txt").is_file()


# ---------------------------------------------------------------------------
# 4. Clean-detached enforcement for container executors & HostVerifyExecutor parity
# ---------------------------------------------------------------------------


def test_clean_detached_enforcement_for_container_executors_and_host_parity(
    temp_repo: Path, tmp_path: Path
) -> None:
    """Container executors fail closed on dirty/non-Git paths and run host-side tamper checks."""
    container_cfg = VerifyExecutorConfig(mode=VerifyExecutorMode.DOCKER_RUN, image=PINNED_IMAGE)
    fake_exec = _FakeContainerVerifyExecutor(container_cfg, runtime_id=f"sha256:{PINNED_DIGEST}")
    scratch_root = tmp_path / "verify-scratch"
    container_sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_scratch_root=scratch_root,
        verify_executor=fake_exec,
    )
    host_sb = GitWorktreeSandbox(temp_repo, protected_paths=[], verify_scratch_root=scratch_root)

    # 1. Non-Git directory: container fails closed, HostVerifyExecutor keeps existing parity
    non_git = tmp_path / "plain-dir"
    non_git.mkdir()
    with pytest.raises(WorkspaceError, match="non-Git directory"):
        container_sb.run_verify(non_git, "echo hello")
    assert fake_exec.requests == []

    host_non_git = host_sb.run_verify(non_git, "echo host-non-git")
    assert host_non_git.succeeded and "host-non-git" in host_non_git.stdout

    # 2. Dirty Git worktree: container fails closed (never mutates worktree), host keeps parity
    wt, _ = container_sb.prepare_worktree("FEAT-066", "fc/FEAT-066-clean-guard", "main")
    try:
        (wt / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
        with pytest.raises(WorkspaceError, match="clean committed Git checkout"):
            container_sb.run_verify(wt, "echo should-not-run")
        assert fake_exec.requests == []

        host_dirty = host_sb.run_verify(wt, "echo host-dirty-ok")
        assert host_dirty.succeeded and "host-dirty-ok" in host_dirty.stdout

        # Commit change -> clean worktree runs inside ephemeral detached scratch checkout
        _git(wt, "add", "dirty.txt")
        _git(wt, "commit", "-m", "commit dirty")
        res = container_sb.run_verify(wt, "pytest -q")
        assert res.succeeded
        assert len(fake_exec.requests) == 1
        req = fake_exec.requests[0]
        assert req.checkout_path.parent == scratch_root
        assert req.checkout_path != wt

        # 3. Host-side `_verify_checkout` tamper detection catches tracked mutation inside container
        tamper_exec = _FakeContainerVerifyExecutor(
            container_cfg,
            runtime_id=f"sha256:{PINNED_DIGEST}",
            tamper_tracked_file="dirty.txt",
        )
        tamper_sb = GitWorktreeSandbox(
            temp_repo,
            protected_paths=[],
            verify_scratch_root=scratch_root,
            verify_executor=tamper_exec,
        )
        tamper_res = tamper_sb.run_verify(wt, "pytest -q")
        assert not tamper_res.succeeded
        assert "changed HEAD, index or tracked files" in tamper_res.stderr
        # Retained coding worktree itself was NEVER mutated
        assert (wt / "dirty.txt").read_text(encoding="utf-8") == "uncommitted\n"
    finally:
        container_sb.cleanup_worktree(wt)


# ---------------------------------------------------------------------------
# 5. Execution-identity digest & honest fail-closed FEAT-063 reuse rules
# ---------------------------------------------------------------------------


def test_execution_identity_digest_and_reuse_rules_across_modes(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Verify resolve_verify_profile and reuse across host, docker_run, and docker_exec."""
    assert is_digest_pinned_image(PINNED_IMAGE) is True
    assert is_digest_pinned_image(FLOATING_IMAGE) is False
    assert is_digest_pinned_image("python@sha256:short") is False

    spec_store = FilesystemSpecStore(
        specs_root_path(temp_repo, load_config(temp_repo)), repo_root=temp_repo
    )
    spec = SpecContract(
        id="FEAT-066",
        kind=SpecKind.FEAT,
        slug="exec-id",
        title="Executor identity",
        target_branch="main",
    )

    def _make_runtime(cfg: ProjectConfig, executor: VerifyExecutor | None = None) -> WorkflowEngine:
        sb = GitWorktreeSandbox(temp_repo, protected_paths=[], verify_executor=executor)
        return WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=runtime_store,
            sandbox=sb,
            runner=MockRunner(),
            host=LocalGitAdapter(temp_repo, runtime_store),
        )

    host_eng = _make_runtime(ProjectConfig(host_id="host-a"))
    pinned_cfg = VerifyExecutorConfig(mode=VerifyExecutorMode.DOCKER_RUN, image=PINNED_IMAGE)
    pinned_exec = _FakeContainerVerifyExecutor(pinned_cfg, runtime_id=f"sha256:{PINNED_DIGEST}")
    pinned_eng = _make_runtime(
        ProjectConfig(host_id="host-a", verify_executor=pinned_cfg), executor=pinned_exec
    )

    # host vs docker_run produce distinct verify profiles
    assert host_eng.runtime.resolve_verify_profile(
        spec, stage="converge"
    ) != pinned_eng.runtime.resolve_verify_profile(spec, stage="converge")

    # Pinned docker_run without extra_ro_mounts allows BOTH same-host and cross-host reuse
    assert host_eng.runtime.verify_executor_allows_reuse(source_host=None) is True
    assert host_eng.runtime.verify_executor_allows_reuse(source_host="   ") is True
    assert pinned_eng.runtime.verify_executor_allows_same_host_reuse() is True
    assert pinned_eng.runtime.verify_executor_allows_cross_host_reuse() is True
    assert pinned_eng.runtime.verify_executor_allows_reuse(source_host="host-b") is True
    assert pinned_eng.runtime.verify_executor_allows_reuse(source_host=None) is True
    assert pinned_eng.runtime.resolve_verify_profile(
        spec, stage="dispatch"
    ) == pinned_eng.runtime.resolve_verify_profile(spec, stage="converge")

    # Pinned docker_run + extra_ro_mounts blocks cross-host and unknown-host reuse (f1 regression)
    ro_cfg = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_RUN,
        image=PINNED_IMAGE,
        extra_ro_mounts=[HostReadOnlyMount(host_path="/opt/data", container_path="/ro/data")],
    )
    ro_exec = _FakeContainerVerifyExecutor(ro_cfg, runtime_id=f"sha256:{PINNED_DIGEST}")
    ro_eng = _make_runtime(
        ProjectConfig(host_id="host-a", verify_executor=ro_cfg), executor=ro_exec
    )
    assert ro_eng.runtime.verify_executor_allows_same_host_reuse() is True
    assert ro_eng.runtime.verify_executor_allows_cross_host_reuse() is False
    assert ro_eng.runtime.verify_executor_allows_reuse(source_host="host-a") is True
    assert ro_eng.runtime.verify_executor_allows_reuse(source_host="host-b") is False
    assert ro_eng.runtime.verify_executor_allows_reuse(source_host=None) is False
    assert ro_eng.runtime.verify_executor_allows_reuse(source_host="   ") is False

    # Floating tag: unresolved runtime identity disables same-host AND cross-host reuse
    float_cfg = VerifyExecutorConfig(mode=VerifyExecutorMode.DOCKER_RUN, image=FLOATING_IMAGE)
    float_unresolved = _FakeContainerVerifyExecutor(float_cfg, runtime_id=None)
    float_unresolved_eng = _make_runtime(
        ProjectConfig(host_id="host-a", verify_executor=float_cfg), executor=float_unresolved
    )
    assert float_unresolved_eng.runtime.verify_executor_allows_same_host_reuse() is False
    assert float_unresolved_eng.runtime.verify_executor_allows_cross_host_reuse() is False
    assert float_unresolved_eng.runtime.resolve_verify_profile(
        spec, stage="dispatch"
    ) != float_unresolved_eng.runtime.resolve_verify_profile(spec, stage="converge")

    # Floating tag WITH resolved runtime identity allows same-host reuse, blocks cross-host,
    # and invalidates when runtime_identity drifts
    float_resolved_v1 = _FakeContainerVerifyExecutor(float_cfg, runtime_id="sha256:" + "1" * 64)
    float_resolved_v2 = _FakeContainerVerifyExecutor(float_cfg, runtime_id="sha256:" + "2" * 64)
    eng_v1 = _make_runtime(
        ProjectConfig(host_id="host-a", verify_executor=float_cfg), executor=float_resolved_v1
    )
    eng_v2 = _make_runtime(
        ProjectConfig(host_id="host-a", verify_executor=float_cfg), executor=float_resolved_v2
    )
    assert eng_v1.runtime.verify_executor_allows_same_host_reuse() is True
    assert eng_v1.runtime.verify_executor_allows_cross_host_reuse() is False
    assert eng_v1.runtime.verify_executor_allows_reuse(source_host="host-a") is True
    assert eng_v1.runtime.verify_executor_allows_reuse(source_host="host-b") is False
    assert eng_v1.runtime.verify_executor_allows_reuse(source_host=None) is False
    assert eng_v1.runtime.verify_executor_allows_reuse(source_host="   ") is False
    assert eng_v1.runtime.resolve_verify_profile(
        spec, stage="converge"
    ) != eng_v2.runtime.resolve_verify_profile(spec, stage="converge")

    # Finalization must preserve A even if the floating tag already points to B.
    assert eng_v2.runtime.verification_fingerprint(
        spec, "a" * 40, verified_identity="sha256:" + "1" * 64
    ) == eng_v1.runtime.verification_fingerprint(spec, "a" * 40)

    # docker_exec ALWAYS disables cross-stage and cross-host reuse
    exec_cfg = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_EXEC,
        container="dev-box",
        mount_mappings=[ContainerMountMapping(host_prefix="/opt/wt", container_prefix="/ws")],
    )
    exec_fake = _FakeContainerVerifyExecutor(exec_cfg, runtime_id="container-id-123")
    exec_eng = _make_runtime(
        ProjectConfig(host_id="host-a", verify_executor=exec_cfg), executor=exec_fake
    )
    assert exec_eng.runtime.verify_executor_allows_same_host_reuse() is False
    assert exec_eng.runtime.verify_executor_allows_cross_host_reuse() is False
    assert exec_eng.runtime.verify_executor_allows_reuse(source_host="host-a") is False
    assert exec_eng.runtime.verify_executor_allows_reuse(source_host="host-b") is False
    assert exec_eng.runtime.resolve_verify_profile(
        spec, stage="dispatch"
    ) != exec_eng.runtime.resolve_verify_profile(spec, stage="converge")


def test_planner_and_converge_enforce_executor_cross_host_and_docker_exec_reuse_gates(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Planner resume and converge stage fail closed on non-reusable container executors."""
    spec_store = FilesystemSpecStore(
        specs_root_path(temp_repo, load_config(temp_repo)), repo_root=temp_repo
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="reuse-gate",
        title="Reuse gate",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    # Create a real feature branch + PR + verified aborted run from host-a
    branch = f"fc/{spec.id}-{spec.slug}"
    host = LocalGitAdapter(temp_repo, runtime_store)
    sb_setup = GitWorktreeSandbox(temp_repo, protected_paths=[])
    wt, base_sha = sb_setup.prepare_worktree(spec.id, branch, "main")
    (wt / "app").mkdir(exist_ok=True)
    (wt / "app" / "x.py").write_text("X = 1\n", encoding="utf-8")
    head_sha = sb_setup.commit_all(wt, "feat: add x")
    sb_setup.cleanup_worktree(wt)
    pr = host.ensure_pull_request(
        spec=spec, branch_name=branch, target_branch="main", head_sha=head_sha, body="test"
    )

    def _check_resume(
        ve_cfg: VerifyExecutorConfig,
        *,
        runtime_id: str | None,
        source_host: str | None,
        local_host: str,
    ) -> tuple[bool, int]:
        fake_exec = _FakeContainerVerifyExecutor(ve_cfg, runtime_id=runtime_id)
        cfg = ProjectConfig(
            host_id=local_host,
            default_verify_cmd="pytest -q",
            verify_executor=ve_cfg,
            protected_branches=["main"],
        )
        eng = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=runtime_store,
            sandbox=GitWorktreeSandbox(temp_repo, protected_paths=[], verify_executor=fake_exec),
            runner=MockRunner({spec.id: MockScenario()}),
            host=host,
        )
        run_id = f"run-{ve_cfg.mode.value}-{source_host}-{local_host}-{id(fake_exec)}"
        prior = runtime_store.create_run(
            RunRecord(
                id=run_id,
                spec_id=spec.id,
                branch_name=branch,
                target_branch="main",
                phase=RunPhase.ABORTED,
                stage=RunStage.CONVERGE,
                executor_host=source_host,
                pr_number=pr.number,
                pr_url=pr.url,
                base_sha=base_sha,
                head_sha=head_sha,
                started_at=utc_now_iso(),
                updated_at=utc_now_iso(),
            )
        )
        eng.runtime.record_step(
            prior.id,
            0,
            StepKind.REVIEW,
            StepStatus.PASSED,
            "Review passed",
            outcome_code=StepOutcomeCode.PASSED.value,
        )
        eng.runtime.record_step(
            prior.id,
            0,
            StepKind.VERIFY,
            StepStatus.PASSED,
            "Local verification passed (pytest -q)",
            outcome_code=StepOutcomeCode.PASSED.value,
        )
        fp = eng.runtime.verification_fingerprint(spec, head_sha, stage="converge")
        runtime_store.record_verification(prior.id, fp)

        handoff = (
            HandoffEnvelope(
                project_id="demo",
                spec_id=spec.id,
                spec_sha=compute_spec_sha(spec),
                executor_host=source_host,
                stage=HandoffStage.DISPATCH,
                state=HandoffState.READY_FOR_CONVERGE,
                branch_name=branch,
                pr_number=pr.number,
                pr_url=pr.url,
                head_sha=head_sha,
                reviewed_head_sha=head_sha,
                review_profile=eng.runtime.resolve_review_profile(stage="converge", spec=spec),
                verify_profile=eng.runtime.resolve_verify_profile(spec, stage="converge"),
            )
            if source_host is not None
            else None
        )
        pr_cache: dict[tuple[str, int | None], PullRequestInfo | None] = {}
        resumed = has_verified_open_pr_for_resume(
            eng.runtime, spec, prior, pr_cache, handoff=handoff
        )
        assert resumed is not None
        _pr, _sha, can_skip = resumed

        # Also exercise run_converge_stage directly with resume_verified_head_sha=head_sha
        fake_exec.requests.clear()
        run_converge_stage(
            eng.runtime,
            eng.convergence,
            eng.merge_queue,
            spec=spec,
            handoff=handoff,
            pr=pr,
            resume_verified_head_sha=head_sha,
        )
        return can_skip, len(fake_exec.requests)

    # 1. Floating-tag docker_run across hosts & unknown source_host=None: cannot skip local checks
    float_cfg = VerifyExecutorConfig(mode=VerifyExecutorMode.DOCKER_RUN, image=FLOATING_IMAGE)
    can_skip_float_xhost, float_xhost_runs = _check_resume(
        float_cfg, runtime_id="sha256:" + "3" * 64, source_host="host-a", local_host="host-b"
    )
    assert can_skip_float_xhost is False
    assert float_xhost_runs >= 1

    can_skip_float_unknown, float_unknown_runs = _check_resume(
        float_cfg, runtime_id="sha256:" + "3" * 64, source_host=None, local_host="host-a"
    )
    assert can_skip_float_unknown is False
    assert float_unknown_runs >= 1

    # 2. Pinned docker_run WITH extra_ro_mounts across hosts: cannot skip local checks
    ro_cfg = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_RUN,
        image=PINNED_IMAGE,
        extra_ro_mounts=[HostReadOnlyMount(host_path="/opt/data", container_path="/ro/data")],
    )
    can_skip_ro_xhost, ro_xhost_runs = _check_resume(
        ro_cfg, runtime_id=f"sha256:{PINNED_DIGEST}", source_host="host-a", local_host="host-b"
    )
    assert can_skip_ro_xhost is False
    assert ro_xhost_runs >= 1

    # 3. docker_exec even on SAME host: cannot skip local checks, converge re-verifies
    exec_cfg = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_EXEC,
        container="dev-box",
        mount_mappings=[ContainerMountMapping(host_prefix="/opt/wt", container_prefix="/ws")],
    )
    can_skip_exec, exec_runs = _check_resume(
        exec_cfg, runtime_id="cid-1", source_host="host-a", local_host="host-a"
    )
    assert can_skip_exec is False
    assert exec_runs >= 1

    # 4. Pinned docker_run WITHOUT extra_ro_mounts across hosts: reuse allowed!
    # Re-open PR on a fresh branch since previous converge merged or paused cleanly
    spec2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="reuse-pinned",
        title="Reuse pinned",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec2.id)
    branch2 = f"fc/{spec2.id}-{spec2.slug}"
    wt2, base2 = sb_setup.prepare_worktree(spec2.id, branch2, "main")
    (wt2 / "app").mkdir(exist_ok=True)
    (wt2 / "app" / "y.py").write_text("Y = 1\n", encoding="utf-8")
    head2 = sb_setup.commit_all(wt2, "feat: add y")
    sb_setup.cleanup_worktree(wt2)
    pr2 = host.ensure_pull_request(
        spec=spec2, branch_name=branch2, target_branch="main", head_sha=head2, body="test"
    )
    pinned_cfg = VerifyExecutorConfig(mode=VerifyExecutorMode.DOCKER_RUN, image=PINNED_IMAGE)
    pinned_exec = _FakeContainerVerifyExecutor(pinned_cfg, runtime_id=f"sha256:{PINNED_DIGEST}")
    pinned_eng = WorkflowEngine(
        repo_root=temp_repo,
        config=ProjectConfig(
            host_id="host-b",
            default_verify_cmd="pytest -q",
            verify_executor=pinned_cfg,
            protected_branches=["main"],
        ),
        spec_store=spec_store,
        store=runtime_store,
        sandbox=GitWorktreeSandbox(temp_repo, protected_paths=[], verify_executor=pinned_exec),
        runner=MockRunner({spec2.id: MockScenario()}),
        host=host,
    )
    prior2 = runtime_store.create_run(
        RunRecord(
            id="run-pinned-xhost",
            spec_id=spec2.id,
            branch_name=branch2,
            target_branch="main",
            phase=RunPhase.ABORTED,
            stage=RunStage.CONVERGE,
            executor_host="host-a",
            pr_number=pr2.number,
            pr_url=pr2.url,
            base_sha=base2,
            head_sha=head2,
            started_at=utc_now_iso(),
            updated_at=utc_now_iso(),
        )
    )
    pinned_eng.runtime.record_step(
        prior2.id, 0, StepKind.REVIEW, StepStatus.PASSED, "Review passed", outcome_code="passed"
    )
    pinned_eng.runtime.record_step(
        prior2.id,
        0,
        StepKind.VERIFY,
        StepStatus.PASSED,
        "Local verification passed (pytest -q)",
        outcome_code="passed",
    )
    runtime_store.record_verification(
        prior2.id, pinned_eng.runtime.verification_fingerprint(spec2, head2, stage="converge")
    )
    handoff2 = HandoffEnvelope(
        project_id="demo",
        spec_id=spec2.id,
        spec_sha=compute_spec_sha(spec2),
        executor_host="host-a",
        stage=HandoffStage.DISPATCH,
        state=HandoffState.READY_FOR_CONVERGE,
        branch_name=branch2,
        pr_number=pr2.number,
        pr_url=pr2.url,
        head_sha=head2,
        reviewed_head_sha=head2,
        review_profile=pinned_eng.runtime.resolve_review_profile(stage="converge", spec=spec2),
        verify_profile=pinned_eng.runtime.resolve_verify_profile(spec2, stage="converge"),
    )
    res2 = has_verified_open_pr_for_resume(pinned_eng.runtime, spec2, prior2, {}, handoff=handoff2)
    assert res2 is not None and res2[2] is True
    resumed_run = run_converge_stage(
        pinned_eng.runtime,
        pinned_eng.convergence,
        pinned_eng.merge_queue,
        spec=spec2,
        handoff=handoff2,
        pr=pr2,
        resume_verified_head_sha=head2,
    )
    assert resumed_run.id != prior2.id and not pinned_exec.requests
    assert pinned_eng.runtime.approval_error(spec2, resumed_run) is None
    pinned_exec._runtime_id = "sha256:" + "e" * 64
    assert pinned_eng.runtime.approval_error(spec2, resumed_run) is not None
    # Also verify VerifyCacheMount and helper exports
    assert VerifyCacheMount(name="pip-cache", target="/cache/pip").name == "pip-cache"
    assert (
        build_same_run_dispatch_proof.__name__ == "build_same_run_dispatch_proof"
        and PR_STATE_OPEN(pr2)
    )


def PR_STATE_OPEN(pr: PullRequestInfo) -> bool:
    return pr.state == PullRequestState.OPEN


def test_host_verify_checkout_rejects_git_tamper_non_retryable_and_allows_stat_refresh(
    temp_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FIX-036: Per-attempt non-retryable host `.git` integrity guard before retry/post-verify."""
    scratch_root = tmp_path / "verify-scratch"
    sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_scratch_root=scratch_root,
        verify_transient_retries=2,
        verify_retry_backoff_sec=0.0,
    )
    wt, _ = sb.prepare_worktree("FIX-036", "fc/FIX-036-host-git-guard", "main")
    try:
        # 1. Benign stat-cache refresh (touch + git diff --exit-code) succeeds cleanly
        res_ok = sb.run_verify(
            wt,
            'python3 -c \'import os; st=os.stat("app/service.py"); '
            'os.utime("app/service.py", (st.st_atime+5, st.st_mtime+5))\' '
            "&& git diff --exit-code -- app/service.py",
        )
        assert res_ok.succeeded, f"stderr={res_ok.stderr}\nstdout={res_ok.stdout}"
        assert list(scratch_root.iterdir()) == []

        # 2. Replacing `.git` with a symlink + emitting fake transient ECONNRESET fails
        #    NON-RETRYABLE on attempt 1 BEFORE retry `git checkout`/`clean` or post-verify `git`!
        real_run_git = sb._run_git
        git_calls_seen: list[list[str]] = []

        def _spy_run_git(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            git_calls_seen.append(list(args))
            return real_run_git(args, **kwargs)

        monkeypatch.setattr(sb, "_run_git", _spy_run_git)

        decoy_dir = tmp_path / "decoy-git-dir"
        decoy_dir.mkdir()
        tamper_cmds = [
            # (a) .git replaced with symlink + fake transient failure
            (
                f"rm -f .git && ln -s {decoy_dir} .git && "
                "echo 'npm error network ECONNRESET "
                "request to https://registry.npmjs.org/x failed' >&2 && exit 1",
                "symlink",
            ),
            # (b) .git pointer altered + exit 0
            (
                f"printf 'gitdir: %s\\n' {decoy_dir} > .git",
                "pointer contents",
            ),
            # (c) host gitdir config tampered (fsmonitor injection) + exit 0
            (
                "gd=$(sed 's/^gitdir: //' .git) && "
                "printf '[core]\\n\\tfsmonitor = evil\\n' >> \"$gd/config\"",
                "gitdir metadata",
            ),
            # (d) host gitdir hook planted + fake transient failure
            (
                "gd=$(sed 's/^gitdir: //' .git) && mkdir -p \"$gd/hooks\" && "
                "printf '#!/bin/sh\\nexit 0\\n' > \"$gd/hooks/post-checkout\" && "
                "echo 'npm error network ECONNRESET "
                "request to https://registry.npmjs.org/x failed' >&2 && exit 1",
                "gitdir metadata",
            ),
            # (e) host gitdir index flag tampered (--assume-unchanged) + exit 0
            (
                "git update-index --assume-unchanged app/service.py",
                "index entries or flags",
            ),
        ]
        for cmd, expected_phrase in tamper_cmds:
            git_calls_seen.clear()
            res = sb.run_verify(wt, cmd)
            assert not res.succeeded, f"Expected tamper rejection for {cmd!r}"
            assert expected_phrase in res.stderr.lower(), (
                f"Expected {expected_phrase!r} in stderr: {res.stderr!r}"
            )
            # NEVER ran retry `git checkout --detach --force` or `git clean -ffdx`!
            assert not any("checkout" in call for call in git_calls_seen), git_calls_seen
            assert not any("clean" in call for call in git_calls_seen), git_calls_seen
            # NEVER ran post-verify `git status --untracked-files=no`!
            assert not any("--untracked-files=no" in call for call in git_calls_seen), (
                git_calls_seen
            )
            # Scratch cleanup MUST NOT invoke `git worktree remove` when `.git` pointer was tampered
            if expected_phrase in {"symlink", "pointer contents"}:
                assert not any(call[:2] == ["worktree", "remove"] for call in git_calls_seen), (
                    git_calls_seen
                )
            assert list(scratch_root.iterdir()) == []
    finally:
        sb.cleanup_worktree(wt)


def test_verify_env_equivalence_snapshot_excludes_manifest_and_host_executor_delivers_path(
    temp_repo: Path, tmp_path: Path, runtime_store: RuntimeStore
) -> None:
    """FEAT-076: Manifest temp path never perturbs equivalence snapshot or stage reuse."""
    sb = GitWorktreeSandbox(temp_repo, protected_paths=[])
    wt, _ = sb.prepare_worktree("FEAT-076-EQ", "fc/FEAT-076-eq", "main")
    try:
        snap_1 = sb.verify_env_equivalence_snapshot(wt)
        snap_2 = sb.verify_env_equivalence_snapshot(wt)
        assert snap_1 == snap_2

        # Ephemeral or spoofed FORGECRUISE_CHANGED_FILES_FILE in base_env must NOT alter snapshot
        snap_with_a = sb.verify_env_equivalence_snapshot(
            wt, base_env={"PATH": "/usr/bin", "FORGECRUISE_CHANGED_FILES_FILE": "/tmp/a.json"}
        )
        snap_with_b = sb.verify_env_equivalence_snapshot(
            wt, base_env={"PATH": "/usr/bin", "FORGECRUISE_CHANGED_FILES_FILE": "/tmp/b.json"}
        )
        snap_without = sb.verify_env_equivalence_snapshot(wt, base_env={"PATH": "/usr/bin"})
        assert snap_with_a == snap_with_b == snap_without

        # Direct HostVerifyExecutor contract: exports manifest path when set, strips spoofed
        # values when None, and rejects symlinked manifest paths fail-closed.
        executor = HostVerifyExecutor()
        manifest_file = tmp_path / "host-manifest.json"
        manifest_file.write_text('{"schema_version": 1, "complete": true}\n', encoding="utf-8")

        print_manifest_cmd = (
            'python3 -c \'import os; print(os.environ.get("FORGECRUISE_CHANGED_FILES_FILE", ""))\''
        )
        res_set = executor.execute(
            VerifyExecutionRequest(
                checkout_path=wt,
                verify_cmd=print_manifest_cmd,
                env={"PATH": "/usr/bin:/bin", "FORGECRUISE_CHANGED_FILES_FILE": "/spoofed"},
                timeout_sec=30.0,
                changed_files_manifest=manifest_file,
            )
        )
        assert res_set.returncode == 0
        assert res_set.stdout.strip() == str(manifest_file.resolve())

        print_absent_cmd = (
            "python3 -c 'import os; "
            'print(os.environ.get("FORGECRUISE_CHANGED_FILES_FILE", "ABSENT"))\''
        )
        res_unset = executor.execute(
            VerifyExecutionRequest(
                checkout_path=wt,
                verify_cmd=print_absent_cmd,
                env={"PATH": "/usr/bin:/bin", "FORGECRUISE_CHANGED_FILES_FILE": "/spoofed"},
                timeout_sec=30.0,
                changed_files_manifest=None,
            )
        )
        assert res_unset.returncode == 0
        assert res_unset.stdout.strip() == "ABSENT"

        sym_manifest = tmp_path / "sym-manifest.json"
        sym_manifest.symlink_to(manifest_file)
        with pytest.raises(WorkspaceError, match="symlinked changed-files manifest"):
            executor.execute(
                VerifyExecutionRequest(
                    checkout_path=wt,
                    verify_cmd="true",
                    env={"PATH": "/usr/bin:/bin"},
                    timeout_sec=30.0,
                    changed_files_manifest=sym_manifest,
                )
            )
    finally:
        sb.cleanup_worktree(wt)

    # Dispatch -> Converge one-pass verification reuse remains intact with manifests active
    cfg = load_config(temp_repo).model_copy(
        update={"protected_branches": [], "default_verify_cmd": "true"}
    )
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX, slug="reuse-check", title="Reuse check", allowed_paths=["app/"]
    )
    spec_store.mark_ready(spec.id)
    runner = MockRunner()
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths),
        runner=runner,
        host=LocalGitAdapter(temp_repo, runtime_store),
    )
    run = engine.tick(spec_id=spec.id)[0]
    assert run.phase == RunPhase.MERGED, run.status_reason
    assert sum(step.kind == StepKind.VERIFY for step in runtime_store.list_steps(run.id)) == 1


def test_qualify_research_replay_executor_and_credential_stripping() -> None:
    """FEAT-084: Pre-invocation replay isolation gate enforces trusted_local vs container."""
    from forgecruise.config import ResearchIsolationMode
    from forgecruise.verify_executors import (
        ReplayIsolationError,
        qualify_research_replay_executor,
        strip_host_credentials_for_replay_env,
    )

    host_exec = HostVerifyExecutor()
    # Trusted local replay allowed ONLY when isolation is neither required nor used during search.
    qual_local = qualify_research_replay_executor(
        host_exec,
        require_isolated=False,
        search_isolation=ResearchIsolationMode.TRUSTED_LOCAL,
    )
    assert qual_local.isolation_mode == ResearchIsolationMode.TRUSTED_LOCAL

    # Refused whenever require_isolated=True OR search ran in isolated_container.
    with pytest.raises(ReplayIsolationError, match="HostVerifyExecutor"):
        qualify_research_replay_executor(host_exec, require_isolated=True)
    with pytest.raises(ReplayIsolationError, match="HostVerifyExecutor"):
        qualify_research_replay_executor(
            host_exec,
            require_isolated=False,
            search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
        )

    # DockerExecVerifyExecutor is always refused for isolated zero-reuse replay.
    de = DockerExecVerifyExecutor(
        VerifyExecutorConfig(
            mode=VerifyExecutorMode.DOCKER_EXEC,
            container="dev-c",
            mount_mappings=[
                ContainerMountMapping(host_prefix="/data/work", container_prefix="/work")
            ],
        )
    )
    with pytest.raises(ReplayIsolationError, match="DockerExecVerifyExecutor"):
        qualify_research_replay_executor(de, require_isolated=False)

    # Host credentials are stripped deterministically from replay env.
    stripped = strip_host_credentials_for_replay_env(
        {
            "LANG": "C.UTF-8",
            "FORGECRUISE_REPLAY_ROLE": "candidate",
            "GITHUB_TOKEN": "ghp_secret",
            "CUSTOM_API_KEY": "sk_secret",
            "AWS_SECRET_ACCESS_KEY": "aws_secret",
            "SSH_AUTH_SOCK": "/tmp/sock",
        }
    )
    assert stripped == {"LANG": "C.UTF-8", "FORGECRUISE_REPLAY_ROLE": "candidate"}


def test_verify_cache_mount_scope_validation_fingerprint_and_host_slot_env(
    temp_repo: Path,
) -> None:
    """FEAT-089: Validate cache_mounts.scope, fingerprint stability, and HostVerifyExecutor slot."""
    # 1. Default scope is SHARED; explicit shared/per_slot accepted; invalid scope/extra rejected
    legacy_mount = VerifyCacheMount(name="pip", target="/cache/pip")
    assert legacy_mount.scope == VerifyCacheMountScope.SHARED
    shared_mount = VerifyCacheMount(
        name="pip", target="/cache/pip", scope=VerifyCacheMountScope.SHARED
    )
    per_slot_mount = VerifyCacheMount(
        name="pip", target="/cache/pip", scope=VerifyCacheMountScope.PER_SLOT
    )
    assert per_slot_mount.scope == VerifyCacheMountScope.PER_SLOT

    for bad_mount in (
        {"name": "pip", "target": "/cache/pip", "scope": "global"},
        {"name": "pip", "target": "/cache/pip", "scope": None},
        {"name": "pip", "target": "/cache/pip", "scope": "per_slot", "unknown": 1},
    ):
        with pytest.raises(ValidationError):
            VerifyCacheMount.model_validate(bad_mount)

    # 2. Pre-change byte-identical fingerprint fixture for shared vs distinct for per_slot
    pre_change_shared_fp = "sha256:5a993039d9b1f9db9634411375f88418392935ff72f1b1fcb2e8a79dcc55b7b4"
    cfg_default = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_RUN,
        image=PINNED_IMAGE,
        cache_mounts=[legacy_mount],
    )
    cfg_explicit_shared = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_RUN,
        image=PINNED_IMAGE,
        cache_mounts=[shared_mount],
    )
    cfg_per_slot = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_RUN,
        image=PINNED_IMAGE,
        cache_mounts=[per_slot_mount],
    )
    assert verify_executor_config_fingerprint(cfg_default) == pre_change_shared_fp
    assert verify_executor_config_fingerprint(cfg_explicit_shared) == pre_change_shared_fp
    assert verify_executor_config_fingerprint(cfg_per_slot) != pre_change_shared_fp

    # 3. HostVerifyExecutor exports FORGECRUISE_VERIFY_SLOT_ID & overrides/strips spoofed host env
    executor = HostVerifyExecutor()
    cmd = 'python3 -c \'import os; print(os.environ.get("FORGECRUISE_VERIFY_SLOT_ID", "ABSENT"))\''
    res_slot = executor.execute(
        VerifyExecutionRequest(
            checkout_path=temp_repo,
            verify_cmd=cmd,
            env={"PATH": "/usr/bin:/bin", "FORGECRUISE_VERIFY_SLOT_ID": "999"},
            timeout_sec=30.0,
            verify_slot_id=2,
        )
    )
    assert res_slot.returncode == 0
    assert res_slot.stdout.strip() == "2"

    res_none = executor.execute(
        VerifyExecutionRequest(
            checkout_path=temp_repo,
            verify_cmd=cmd,
            env={"PATH": "/usr/bin:/bin", "FORGECRUISE_VERIFY_SLOT_ID": "999"},
            timeout_sec=30.0,
            verify_slot_id=None,
        )
    )
    assert res_none.returncode == 0
    assert res_none.stdout.strip() == "ABSENT"

    for bad_slot in (-1, True):
        with pytest.raises(WorkspaceError, match="verify_slot_id"):
            executor.execute(
                VerifyExecutionRequest(
                    checkout_path=temp_repo,
                    verify_cmd="true",
                    env={"PATH": "/usr/bin:/bin"},
                    timeout_sec=30.0,
                    verify_slot_id=bad_slot,  # type: ignore[arg-type]
                )
            )
