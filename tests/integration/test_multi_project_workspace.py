"""Integration tests for multi-project workspaces, managed clones, and bootstrap isolation."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml
from forgecruise.api.app import create_app
from forgecruise.cli.main import app
from forgecruise.config import (
    ENV_PROJECT,
    ENV_REPO_PATH,
    ENV_WORKSPACE,
    ConfigError,
    HostKind,
    RunnerKind,
    WorkspaceConfig,
    WorkspaceMode,
    is_engine_version_compatible,
    load_workspace_project_context,
    normalize_git_url,
    resolve_workspace,
    save_workspace_config,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import NeedsHumanGate, RunPhase, SpecKind, SpecStatus
from forgecruise.repos import RepoManager
from forgecruise.runners.mock import MockRunner
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox, build_sanitized_env
from typer.testing import CliRunner

cli_runner = CliRunner()


def _create_bare_origin(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    name: str = "service-alpha",
) -> tuple[Path, Path]:
    """Create a seed repo pushed to a local bare remote simulating GitHub `repo_url`."""
    seed = git_repo_factory(tmp_path / f"{name}-seed")
    bare = tmp_path / f"{name}.git"
    git_base = ["/usr/bin/git", "-c", "core.hooksPath=/dev/null"]
    subprocess.run([*git_base, "init", "--bare", str(bare)], check=True, capture_output=True)
    subprocess.run(
        [*git_base, "remote", "add", "origin", str(bare)],
        cwd=seed,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [*git_base, "push", "-u", "origin", "main"],
        cwd=seed,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [*git_base, "symbolic-ref", "HEAD", "refs/heads/main"],
        cwd=bare,
        check=True,
        capture_output=True,
    )
    return seed, bare


def test_normalize_git_url_and_engine_version_comparison() -> None:
    assert (
        normalize_git_url("https://github.com/Example-Org/ForgeCruise.git")
        == normalize_git_url("git@github.com:example-org/forgecruise.git")
        == normalize_git_url("ssh://git@github.com/example-org/forgecruise")
        == "github.com/example-org/forgecruise"
    )
    assert is_engine_version_compatible("1.1.0", "1.1.0") is True
    assert is_engine_version_compatible("1.2.0", "1.1.0") is True
    assert is_engine_version_compatible("1.0.9", "1.1.0") is False


def test_multi_project_config_layering_and_workspace_discovery(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    ws = tmp_path / "engineering-specs"
    ws.mkdir()
    save_workspace_config(
        ws,
        WorkspaceConfig(
            min_engine_version="1.1.0",
            runner=RunnerKind.CODEX,
            host=HostKind.GITHUB,
            max_autofix_rounds=3,
        ),
    )

    proj_dir = ws / "projects" / "alpha"
    proj_dir.mkdir(parents=True)
    (proj_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "project_name": "alpha-service",
                "repo_url": "https://github.com/example-org/alpha.git",
                "default_branch": "main",
                "default_verify_cmd": "pytest -q",
                "prepend_worktree_pythonpath": True,
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    # 1. Workspace root without --project raises ConfigError listing available projects
    with pytest.raises(ConfigError, match="alpha"):
        resolve_workspace(ws, explicit_path=True, env={})

    # 2. Subdir auto-detects project and inherits workspace defaults
    ctx_sub = resolve_workspace(proj_dir, explicit_path=True, env={})
    assert ctx_sub.mode == WorkspaceMode.MULTI_PROJECT
    assert ctx_sub.project_id == "alpha"
    assert ctx_sub.config.runner == RunnerKind.CODEX
    assert ctx_sub.config.host == HostKind.GITHUB
    assert ctx_sub.config.max_autofix_rounds == 3
    assert ctx_sub.config.prepend_worktree_pythonpath is True
    assert ctx_sub.is_managed_checkout is True
    assert ctx_sub.target_repo == (ws / ".forgecruise" / "state" / "repos" / "alpha").resolve()
    assert ctx_sub.cli_project_flag == " --project alpha"

    # 3. Gitignored `.forgecruise/local.yaml` overrides repo_path & runner cleanly
    local_override_repo = git_repo_factory(tmp_path / "local-alpha")
    (ws / ".forgecruise" / "local.yaml").write_text(
        yaml.safe_dump(
            {
                "runner": "mock",
                "projects": {
                    "alpha": {
                        "repo_path": str(local_override_repo),
                        "host": "local",
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    ctx_local = load_workspace_project_context(ws, "alpha", env={})
    assert ctx_local.config.runner == RunnerKind.MOCK
    assert ctx_local.config.host == HostKind.LOCAL
    assert ctx_local.is_managed_checkout is False
    assert ctx_local.target_repo == local_override_repo.resolve()

    # 4. Env var FORGECRUISE_REPO_PATH takes precedence over local.yaml
    env_repo = tmp_path / "env-override-repo"
    env_repo.mkdir()
    ctx_env = load_workspace_project_context(ws, "alpha", env={ENV_REPO_PATH: str(env_repo)})
    assert ctx_env.target_repo == env_repo.resolve()

    # 5. FORGECRUISE_WORKSPACE + git remote origin auto-matches pure target repo
    pure_repo = git_repo_factory(tmp_path / "pure-alpha")
    subprocess.run(
        [
            "/usr/bin/git",
            "-c",
            "core.hooksPath=/dev/null",
            "remote",
            "add",
            "origin",
            "git@github.com:example-org/alpha.git",
        ],
        cwd=pure_repo,
        check=True,
        capture_output=True,
    )
    ctx_auto = resolve_workspace(
        pure_repo,
        explicit_path=False,
        env={ENV_WORKSPACE: str(ws)},
    )
    assert ctx_auto.mode == WorkspaceMode.MULTI_PROJECT
    assert ctx_auto.project_id == "alpha"

    # 6. Explicit --path on uninitialized pure repo must NOT silently fall back to env workspace
    with pytest.raises(ConfigError, match="No ForgeCruise configuration"):
        resolve_workspace(
            pure_repo,
            explicit_path=True,
            env={ENV_WORKSPACE: str(ws), ENV_PROJECT: "alpha"},
        )


def test_managed_clone_setup_verify_isolation_and_clean_control_plane(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    _seed, bare = _create_bare_origin(tmp_path, git_repo_factory, name="alpha")
    ws = tmp_path / "engineering-specs"

    # 1. Initialize workspace and add project pointing at bare repo via CLI
    ws_res = cli_runner.invoke(
        app,
        ["workspace", "init", "--path", str(ws), "--runner", "mock", "--host", "local", "--json"],
    )
    assert ws_res.exit_code == 0, ws_res.stdout
    gitignore_text = (ws / ".gitignore").read_text(encoding="utf-8")
    assert ".forgecruise/state/" in gitignore_text
    assert ".forgecruise/local.yaml" in gitignore_text

    marker_cmd = (
        'printf "%s|%s" "$FORGECRUISE_PROJECT_ID" "$FORGECRUISE_STATE_DIR" '
        '> "$FORGECRUISE_STATE_DIR/setup.marker"'
    )
    add_res = cli_runner.invoke(
        app,
        [
            "project",
            "add",
            "alpha",
            "--repo-url",
            str(bare),
            "--default-branch",
            "main",
            "--setup-cmd",
            marker_cmd,
            "--verify-cmd",
            'test -n "$FORGECRUISE_WORKTREE_DIR" && test -n "$FORGECRUISE_STATE_DIR"',
            "--prepend-worktree-pythonpath",
            "--sync",
            "--path",
            str(ws),
            "--json",
        ],
    )
    assert add_res.exit_code == 0, add_res.stdout
    add_data = json.loads(add_res.stdout)
    assert add_data["sync"]["action"] == "cloned"
    assert add_data["sync"]["setup_executed"] is True

    ctx = load_workspace_project_context(ws, "alpha")
    assert (ctx.state_dir / "setup.marker").read_text(encoding="utf-8") == (
        f"alpha|{ctx.state_dir}"
    )

    # 2. project list & doctor report multi-project state cleanly
    list_res = cli_runner.invoke(app, ["project", "list", "--path", str(ws), "--json"])
    assert list_res.exit_code == 0
    projects = json.loads(list_res.stdout)
    assert len(projects) == 1
    assert projects[0]["project_id"] == "alpha"
    assert projects[0]["repo_ready"] is True

    doc_res = cli_runner.invoke(app, ["doctor", "--path", str(ws), "--project", "alpha", "--json"])
    assert doc_res.exit_code == 0, doc_res.stdout
    doc_data = json.loads(doc_res.stdout)
    assert doc_data["ok"] is True
    assert doc_data["workspace_mode"] == "multi_project"
    assert doc_data["engine_version_ok"] is True
    assert doc_data["managed_repo_synced"] is True

    # 3. Create & mark ready a Spec, run once (pauses at awaiting_pr_approval on protected `main`)
    new_res = cli_runner.invoke(
        app,
        [
            "spec",
            "new",
            "fix",
            "managed-delivery",
            "--allowed-path",
            "app/",
            "--path",
            str(ws),
            "-p",
            "alpha",
            "--json",
        ],
    )
    assert new_res.exit_code == 0, new_res.stdout
    spec_id = json.loads(new_res.stdout)["id"]

    rdy_res = cli_runner.invoke(
        app, ["spec", "ready", spec_id, "--path", str(ws), "-p", "alpha", "--json"]
    )
    assert rdy_res.exit_code == 0

    spec_file = ctx.specs_root / "active" / f"{spec_id}-managed-delivery" / "spec.md"
    before_run_raw = spec_file.read_text(encoding="utf-8")

    run_res = cli_runner.invoke(
        app, ["run", "once", "--spec", spec_id, "--path", str(ws), "-p", "alpha", "--json"]
    )
    assert run_res.exit_code == 0, run_res.stdout
    executed = json.loads(run_res.stdout)["executed_runs"]
    assert len(executed) == 1
    assert executed[0]["needs_human_gate"] == "awaiting_pr_approval"
    assert "--project alpha" in executed[0]["suggested_cli"]

    # Control-plane spec.md must stay completely untouched while paused at needs_human!
    assert spec_file.read_text(encoding="utf-8") == before_run_raw

    # Yet `spec show` and FastAPI `/api/overview` & `/api/specs` project `needs_human` accurately
    show_res = cli_runner.invoke(
        app, ["spec", "show", spec_id, "--path", str(ws), "-p", "alpha", "--json"]
    )
    assert show_res.exit_code == 0
    show_data = json.loads(show_res.stdout)
    assert show_data["status"] == "needs_human"
    assert show_data["active_gate"] == "awaiting_pr_approval"
    assert "--project alpha" in show_data["suggested_cli"]

    fastapi_app = create_app(ctx)
    assert fastapi_app.state.workspace_context.project_id == "alpha"

    # 4. Approve PR -> merges into managed repo and archives Spec in control plane
    approve_res = cli_runner.invoke(
        app, ["pr", "approve", spec_id, "--path", str(ws), "-p", "alpha", "--json"]
    )
    assert approve_res.exit_code == 0, approve_res.stdout
    assert json.loads(approve_res.stdout)["phase"] == "merged"
    assert not spec_file.exists()
    archived_file = ctx.specs_root / "archive" / f"{spec_id}-managed-delivery" / "spec.md"
    assert archived_file.is_file()
    assert (ctx.target_repo / "app" / "fc_fix_001.py").is_file()


def test_sandbox_bootstrap_env_isolation_and_worktree_pythonpath(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    repo = git_repo_factory(tmp_path / "bootstrap-target")
    sandbox = GitWorktreeSandbox(
        repo,
        protected_paths=["tests/"],
        worktrees_root=tmp_path / "worktrees",
        state_dir=tmp_path / "state",
        project_id="forgecruise",
        include_engine_python=False,
        prepend_worktree_pythonpath=True,
    )

    # Host VIRTUAL_ENV & PYTHONPATH must be stripped when include_engine_python=False
    clean_env = build_sanitized_env(
        base_env={
            "PATH": "/usr/bin:/bin",
            "VIRTUAL_ENV": "/opt/outer-engine-venv",
            "PYTHONPATH": "/opt/outer-engine-src",
            "GH_TOKEN": "ghp_secret",
        },
        include_engine_python=False,
    )
    assert "VIRTUAL_ENV" not in clean_env
    assert "PYTHONPATH" not in clean_env
    assert "GH_TOKEN" not in clean_env

    # run_verify prepends worktree_path to PYTHONPATH and exposes control-plane dirs
    wt_path, _sha = sandbox.prepare_worktree("FIX-009", "fc/FIX-009-check", "main")
    res = sandbox.run_verify(
        wt_path,
        'printf "%s|%s|%s" "$PYTHONPATH" "$FORGECRUISE_WORKTREE_DIR" "$FORGECRUISE_STATE_DIR"',
    )
    assert res.succeeded
    pp, wt_env, state_env = res.stdout.split("|")
    assert pp.split(os.pathsep)[0] == str(wt_path)
    assert wt_env == str(wt_path)
    assert state_env == str(tmp_path / "state")
    sandbox.cleanup_worktree(wt_path)


def test_repo_manager_detects_origin_mismatch(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    _seed1, bare1 = _create_bare_origin(tmp_path, git_repo_factory, name="one")
    _seed2, bare2 = _create_bare_origin(tmp_path, git_repo_factory, name="two")
    ws = tmp_path / "ws"
    save_workspace_config(ws, WorkspaceConfig())
    proj_dir = ws / "projects" / "one"
    proj_dir.mkdir(parents=True)
    (proj_dir / "config.yaml").write_text(
        yaml.safe_dump({"project_name": "one", "repo_url": str(bare1), "default_branch": "main"}),
        encoding="utf-8",
    )

    ctx1 = load_workspace_project_context(ws, "one")
    mgr = RepoManager()
    assert mgr.ensure_ready(ctx1).action == "cloned"

    # Point project config at bare2 -> RepoManager refuses mismatched origin
    (proj_dir / "config.yaml").write_text(
        yaml.safe_dump({"project_name": "one", "repo_url": str(bare2), "default_branch": "main"}),
        encoding="utf-8",
    )
    ctx2 = load_workspace_project_context(ws, "one")
    with pytest.raises(Exception, match="does not match configured repo_url"):
        mgr.ensure_ready(ctx2)


def test_external_control_plane_workflow_engine_does_not_require_spec_in_target_repo(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    target_repo = git_repo_factory(tmp_path / "pure-target")
    control_dir = tmp_path / "external-specs" / "projects" / "pure-target"
    specs_root = control_dir / "specs"
    spec_store = FilesystemSpecStore(specs_root, repo_root=control_dir)
    spec_store.ensure_dirs()

    with RuntimeStore(tmp_path / "state" / "runtime.db") as store:
        cfg_ctx_ws = tmp_path / "external-specs"
        save_workspace_config(
            cfg_ctx_ws, WorkspaceConfig(runner=RunnerKind.MOCK, host=HostKind.LOCAL)
        )
        (control_dir / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "project_name": "pure-target",
                    "repo_path": str(target_repo),
                    "default_branch": "main",
                    "default_verify_cmd": "pytest -q",
                }
            ),
            encoding="utf-8",
        )
        ctx = load_workspace_project_context(cfg_ctx_ws, "pure-target")
        sandbox = GitWorktreeSandbox(
            ctx.target_repo,
            protected_paths=ctx.config.protected_paths,
            worktrees_root=ctx.worktrees_dir,
        )
        engine = WorkflowEngine(
            repo_root=ctx.target_repo,
            config=ctx.config,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=MockRunner(),
            host=LocalGitAdapter(ctx.target_repo, store),
            cli_project_flag=ctx.cli_project_flag,
        )

        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="clean-external",
            title="Deliver change from external control plane",
            target_branch="main",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(spec.id)

        runs = engine.tick()
        assert len(runs) == 1
        assert runs[0].phase == RunPhase.NEEDS_HUMAN
        assert runs[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert spec_store.get_spec(spec.id).status == SpecStatus.READY
        # Target repo has zero specs/ or .forgecruise/ pollution
        assert not (target_repo / "specs").exists()
        assert not (target_repo / ".forgecruise").exists()
