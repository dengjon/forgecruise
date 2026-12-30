"""Integration tests for multi-project workspaces, managed clones, and bootstrap isolation."""

from __future__ import annotations

import json
import os
import shlex
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml
from forgecruise.api.app import create_app
from forgecruise.cli.main import app
from forgecruise.config import (
    ENV_HANDOFF_MODE,
    ENV_HOST_ID,
    ENV_OWNER,
    ENV_PROJECT,
    ENV_REPO_PATH,
    ENV_WORKER_ROLE,
    ENV_WORKSPACE,
    ConfigError,
    HandoffMode,
    HostAuthConfig,
    HostKind,
    PrCreationMode,
    RunnerKind,
    SpecIdStrategy,
    WorkerRole,
    WorkspaceConfig,
    WorkspaceMode,
    config_file_path,
    is_engine_version_compatible,
    load_workspace_config,
    load_workspace_project_context,
    normalize_git_url,
    resolve_workspace,
    save_workspace_config,
    workspace_config_path,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import DispatchMode, NeedsHumanGate, RunPhase, SpecKind, SpecStatus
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

    # run_verify prepends the active checkout to PYTHONPATH and exposes control-plane dirs
    wt_path, _sha = sandbox.prepare_worktree("FIX-009", "fc/FIX-009-check", "main")
    res = sandbox.run_verify(
        wt_path,
        'printf "%s|%s|%s|%s" "$PYTHONPATH" "$FORGECRUISE_WORKTREE_DIR" '
        '"$FORGECRUISE_STATE_DIR" "$(pwd)"',
    )
    assert res.succeeded
    pp, wt_env, state_env, cwd_env = res.stdout.split("|")
    assert pp.split(os.pathsep)[0] == cwd_env
    assert wt_env == cwd_env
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


def _dummy_pem() -> str:
    begin = "-----" + "BEGIN RSA " + "PRIVATE KEY-----"
    end = "-----" + "END RSA " + "PRIVATE KEY-----"
    return f"{begin}\nMIIEFAKEWORKSPACETESTKEY\n{end}\n"


def test_workspace_init_scaffolding_github_app_and_mode_guardrails(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    # 1. Partial github_app flags fail cleanly without creating workspace files
    partial_ws = tmp_path / "partial-ws"
    only_app = cli_runner.invoke(
        app,
        ["workspace", "init", "--path", str(partial_ws), "--app-id", "111", "--json"],
    )
    assert only_app.exit_code == 1
    assert not workspace_config_path(partial_ws).exists()

    only_inst = cli_runner.invoke(
        app,
        ["workspace", "init", "--path", str(partial_ws), "--installation-id", "222", "--json"],
    )
    assert only_inst.exit_code == 1
    assert not workspace_config_path(partial_ws).exists()

    # 2. Full workspace init creates .gitignore entries, starter docs, and persists github_app
    ws = tmp_path / "engineering-specs"
    init_res = cli_runner.invoke(
        app,
        [
            "workspace",
            "init",
            "--path",
            str(ws),
            "--runner",
            "mock",
            "--host",
            "github",
            "--app-id",
            "111",
            "--installation-id",
            "222",
            "--bot-name",
            "custom-bot[bot]",
            "--bot-email",
            "custom-bot@example.com",
            "--private-key-path",
            "~/.config/forgecruise/custom.pem",
            "--json",
        ],
    )
    assert init_res.exit_code == 0, init_res.stdout
    init_data = json.loads(init_res.stdout)
    assert init_data["ok"] is True
    assert init_data["created_docs"] == ["README.md", "AGENTS.md"]
    assert init_data["host"] == "github"

    gitignore_lines = (ws / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".forgecruise/state/" in gitignore_lines
    assert ".forgecruise/local.yaml" in gitignore_lines
    assert "*.pem" in gitignore_lines

    readme_text = (ws / "README.md").read_text(encoding="utf-8")
    assert ".forgecruise/workspace.yaml" in readme_text
    assert ".forgecruise/local.yaml" in readme_text
    assert "FORGECRUISE_WORKSPACE" in readme_text
    assert "forgecruise project add" in readme_text
    assert "forgecruise bot setup" in readme_text
    assert "forgecruise serve" in readme_text

    agents_text = (ws / "AGENTS.md").read_text(encoding="utf-8")
    assert ".forgecruise/local.yaml" in agents_text
    assert ".forgecruise/state/" in agents_text
    assert "needs_human" in agents_text
    assert "spec.md" in agents_text

    ws_cfg = load_workspace_config(ws)
    assert ws_cfg.github_app is not None
    assert ws_cfg.github_app.app_id == 111
    assert ws_cfg.github_app.installation_id == 222
    assert ws_cfg.github_app.bot_name == "custom-bot[bot]"
    assert ws_cfg.github_app.bot_email == "custom-bot@example.com"
    assert ws_cfg.github_app.private_key_path == "~/.config/forgecruise/custom.pem"

    # 3. Re-running workspace init is idempotent and never overwrites user-edited docs
    (ws / "README.md").write_text("# Custom User README\n", encoding="utf-8")
    rerun_res = cli_runner.invoke(
        app,
        ["workspace", "init", "--path", str(ws), "--json"],
    )
    assert rerun_res.exit_code == 0, rerun_res.stdout
    assert json.loads(rerun_res.stdout)["created_docs"] == []
    assert (ws / "README.md").read_text(encoding="utf-8") == "# Custom User README\n"

    # 4. Pre-existing README.md is preserved while missing AGENTS.md is created
    partial_docs_ws = tmp_path / "partial-docs-ws"
    partial_docs_ws.mkdir()
    (partial_docs_ws / "README.md").write_text("# Keep Me\n", encoding="utf-8")
    partial_docs_res = cli_runner.invoke(
        app,
        ["workspace", "init", "--path", str(partial_docs_ws), "--json"],
    )
    assert partial_docs_res.exit_code == 0, partial_docs_res.stdout
    assert json.loads(partial_docs_res.stdout)["created_docs"] == ["AGENTS.md"]
    assert (partial_docs_ws / "README.md").read_text(encoding="utf-8") == "# Keep Me\n"
    assert (partial_docs_ws / "AGENTS.md").is_file()

    # 5. --no-docs skips starter doc generation
    nodocs_ws = tmp_path / "nodocs-ws"
    nodocs_res = cli_runner.invoke(
        app,
        ["workspace", "init", "--path", str(nodocs_ws), "--no-docs", "--json"],
    )
    assert nodocs_res.exit_code == 0, nodocs_res.stdout
    assert json.loads(nodocs_res.stdout)["created_docs"] == []
    assert not (nodocs_ws / "README.md").exists()
    assert not (nodocs_ws / "AGENTS.md").exists()

    # 6. Non-JSON output prints Next steps (with bot setup for github host)
    gh_text_ws = tmp_path / "gh-text-ws"
    gh_text_res = cli_runner.invoke(
        app,
        ["workspace", "init", "--path", str(gh_text_ws), "--host", "github"],
    )
    assert gh_text_res.exit_code == 0, gh_text_res.stdout
    assert "Next steps:" in gh_text_res.stdout
    assert "forgecruise project add" in gh_text_res.stdout
    assert "forgecruise bot setup" in gh_text_res.stdout
    assert "forgecruise doctor" in gh_text_res.stdout

    # 7. Mode-conflict guardrails: `init` fails in workspace; `workspace init` fails in single-repo
    mix_init = cli_runner.invoke(app, ["init", "--path", str(ws), "--json"])
    assert mix_init.exit_code == 1
    assert "project add" in json.loads(mix_init.stdout)["error"]
    assert not config_file_path(ws).exists()

    single_repo = git_repo_factory(tmp_path / "single-repo")
    single_init = cli_runner.invoke(app, ["init", "--path", str(single_repo)])
    assert single_init.exit_code == 0, single_init.stdout
    assert "forgecruise workspace init" in single_init.stdout

    mix_ws = cli_runner.invoke(app, ["workspace", "init", "--path", str(single_repo), "--json"])
    assert mix_ws.exit_code == 1
    assert "single-repo" in json.loads(mix_ws.stdout)["error"].lower()
    assert not workspace_config_path(single_repo).exists()


def test_workspace_bot_setup_one_step_persistence_and_atomic_validation(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "bot-ws"
    init_res = cli_runner.invoke(
        app,
        ["workspace", "init", "--path", str(ws), "--no-docs", "--json"],
    )
    assert init_res.exit_code == 0, init_res.stdout

    ext_key = tmp_path / "keys" / "ws-bot.pem"
    pem_text = _dummy_pem()

    # 1. Partial flags when no github_app exists fail before mutating config or writing key
    partial_res = cli_runner.invoke(
        app,
        [
            "bot",
            "setup",
            "--path",
            str(ws),
            "--app-id",
            "555",
            "--dest",
            str(ext_key),
            "--stdin",
            "--no-verify",
            "--json",
        ],
        input=pem_text,
    )
    assert partial_res.exit_code == 1
    assert load_workspace_config(ws).github_app is None
    assert not ext_key.exists()

    # 2. Forbidden in-repo destination rejected BEFORE persisting github_app
    in_repo_res = cli_runner.invoke(
        app,
        [
            "bot",
            "setup",
            "--path",
            str(ws),
            "--app-id",
            "555",
            "--installation-id",
            "666",
            "--dest",
            str(ws / "leaked.pem"),
            "--stdin",
            "--no-verify",
            "--json",
        ],
        input=pem_text,
    )
    assert in_repo_res.exit_code == 1
    assert "inside repository" in json.loads(in_repo_res.stdout)["error"]
    assert load_workspace_config(ws).github_app is None
    assert not (ws / "leaked.pem").exists()

    # 3. Invalid PEM input rejected BEFORE persisting github_app
    bad_pem_res = cli_runner.invoke(
        app,
        [
            "bot",
            "setup",
            "--path",
            str(ws),
            "--app-id",
            "555",
            "--installation-id",
            "666",
            "--dest",
            str(ext_key),
            "--stdin",
            "--no-verify",
            "--json",
        ],
        input="not-valid-pem-or-base64!!!",
    )
    assert bad_pem_res.exit_code == 1
    assert load_workspace_config(ws).github_app is None
    assert not ext_key.exists()

    # 4. Valid one-step setup creates github_app in workspace.yaml and installs 0600 key
    ok_res = cli_runner.invoke(
        app,
        [
            "bot",
            "setup",
            "--path",
            str(ws),
            "--app-id",
            "555",
            "--installation-id",
            "666",
            "--bot-name",
            "ws-bot[bot]",
            "--bot-email",
            "ws-bot@example.com",
            "--dest",
            str(ext_key),
            "--stdin",
            "--no-verify",
            "--json",
        ],
        input=pem_text,
    )
    assert ok_res.exit_code == 0, ok_res.stdout
    ok_data = json.loads(ok_res.stdout)
    assert ok_data["ok"] is True
    assert ok_data["config_updated"] is True
    assert ext_key.is_file()
    assert stat.S_IMODE(ext_key.stat().st_mode) == 0o600

    raw_ws_yaml = workspace_config_path(ws).read_text(encoding="utf-8")
    assert "PRIVATE KEY" not in raw_ws_yaml
    assert "MIIEFAKEWORKSPACETESTKEY" not in raw_ws_yaml

    ws_cfg = load_workspace_config(ws)
    assert ws_cfg.github_app is not None
    assert ws_cfg.github_app.app_id == 555
    assert ws_cfg.github_app.installation_id == 666
    assert ws_cfg.github_app.bot_name == "ws-bot[bot]"
    assert ws_cfg.github_app.bot_email == "ws-bot@example.com"
    assert Path(ws_cfg.github_app.private_key_path).resolve() == ext_key.resolve()

    # 5. Missing --force fails BEFORE mutating workspace.yaml
    no_force_res = cli_runner.invoke(
        app,
        [
            "bot",
            "setup",
            "--path",
            str(ws),
            "--app-id",
            "999",
            "--stdin",
            "--no-verify",
            "--json",
        ],
        input=pem_text,
    )
    assert no_force_res.exit_code == 1
    assert load_workspace_config(ws).github_app is not None
    assert load_workspace_config(ws).github_app.app_id == 555

    # 6. Updating a subset of fields when github_app already exists preserves other fields
    upd_res = cli_runner.invoke(
        app,
        [
            "bot",
            "setup",
            "--path",
            str(ws),
            "--bot-name",
            "ws-bot-v2[bot]",
            "--force",
            "--stdin",
            "--no-verify",
            "--json",
        ],
        input=pem_text,
    )
    assert upd_res.exit_code == 0, upd_res.stdout
    assert json.loads(upd_res.stdout)["config_updated"] is True
    ws_cfg_after = load_workspace_config(ws)
    assert ws_cfg_after.github_app is not None
    assert ws_cfg_after.github_app.app_id == 555
    assert ws_cfg_after.github_app.installation_id == 666
    assert ws_cfg_after.github_app.bot_name == "ws-bot-v2[bot]"


def test_multi_project_dual_loop_and_host_auth_layer_precedence(tmp_path: Path) -> None:
    """Verify Workspace -> Project -> local.yaml (global & project) -> Env precedence."""
    ws = tmp_path / "team-workspace"
    ws.mkdir()
    save_workspace_config(
        ws,
        WorkspaceConfig(
            runner=RunnerKind.ANTIGRAVITY,
            host=HostKind.BITBUCKET,
            worker_role=WorkerRole.ALL,
            handoff_mode=HandoffMode.GIT_STATE,
            handoff_branch="fc/state",
            pr_creation_mode=PrCreationMode.SHARED_BOT,
            default_dispatch_mode=DispatchMode.LOCAL,
            spec_id_strategy=SpecIdStrategy.SCOPED,
            max_dispatch_autofix_rounds=2,
            dispatch_verify_cmd="pytest tests/unit -q",
            converge_verify_cmd="pytest -q",
            converge_runner=RunnerKind.CODEX,
            converge_model="gemini-2.5-pro",
            host_auth=HostAuthConfig(
                provider="bitbucket",
                flavor="server",
                api_base_url="https://bitbucket.internal/rest/api/1.0",
                project_key="PLATFORM",
                bot_name="fc-shared-bot",
                token_env="BB_BOT_TOKEN",
            ),
        ),
    )

    proj_dir = ws / "projects" / "billing"
    proj_dir.mkdir(parents=True)
    (proj_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "project_name": "billing-api",
                "repo_url": "https://bitbucket.internal/scm/platform/billing.git",
                "default_branch": "main",
                "max_dispatch_autofix_rounds": 1,
                "converge_verify_cmd": "pytest tests/integration -q",
                "host_auth": {
                    "provider": "bitbucket",
                    "repo_slug": "billing",
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    # Layer 1 + 2: workspace defaults + project overrides + same-provider host_auth merge
    ctx_base = load_workspace_project_context(ws, "billing", env={})
    assert ctx_base.config.worker_role == WorkerRole.ALL
    assert ctx_base.config.handoff_mode == HandoffMode.GIT_STATE
    assert ctx_base.config.pr_creation_mode == PrCreationMode.SHARED_BOT
    assert ctx_base.config.default_dispatch_mode == DispatchMode.LOCAL
    assert ctx_base.config.spec_id_strategy == SpecIdStrategy.SCOPED
    assert ctx_base.config.max_dispatch_autofix_rounds == 1
    assert ctx_base.config.dispatch_verify_cmd == "pytest tests/unit -q"
    assert ctx_base.config.converge_verify_cmd == "pytest tests/integration -q"
    assert ctx_base.config.converge_runner == RunnerKind.CODEX
    assert ctx_base.config.converge_model == "gemini-2.5-pro"
    assert ctx_base.config.host_auth is not None
    assert ctx_base.config.host_auth.provider == "bitbucket"
    assert ctx_base.config.host_auth.flavor == "server"
    assert ctx_base.config.host_auth.project_key == "PLATFORM"
    assert ctx_base.config.host_auth.repo_slug == "billing"
    assert ctx_base.config.host_auth.token_env == "BB_BOT_TOKEN"

    # Layer 3a + 3b: `.forgecruise/local.yaml` global & per-project overrides
    (ws / ".forgecruise" / "local.yaml").write_text(
        yaml.safe_dump(
            {
                "worker_role": "dispatch",
                "owner_filter": "dennis",
                "host_id": "dennis-laptop",
                "pr_creation_mode": "local_bot",
                "projects": {
                    "billing": {
                        "dispatch_verify_cmd": "pytest tests/unit/test_billing.py -q",
                        "converge_runner": "antigravity",
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    ctx_local = load_workspace_project_context(ws, "billing", env={})
    assert ctx_local.config.worker_role == WorkerRole.DISPATCH
    assert ctx_local.config.owner_filter == "dennis"
    assert ctx_local.config.host_id == "dennis-laptop"
    assert ctx_local.config.pr_creation_mode == PrCreationMode.LOCAL_BOT
    assert ctx_local.config.dispatch_verify_cmd == "pytest tests/unit/test_billing.py -q"
    assert ctx_local.config.converge_runner == RunnerKind.ANTIGRAVITY

    # Layer 4: Environment overrides take highest precedence
    ctx_env = load_workspace_project_context(
        ws,
        "billing",
        env={
            ENV_WORKER_ROLE: "converge",
            ENV_OWNER: "alice",
            ENV_HOST_ID: "ci-converge-01",
            ENV_HANDOFF_MODE: "none",
        },
    )
    assert ctx_env.config.worker_role == WorkerRole.CONVERGE
    assert ctx_env.config.owner_filter == "alice"
    assert ctx_env.config.host_id == "ci-converge-01"
    assert ctx_env.config.handoff_mode == HandoffMode.NONE

    # Switching host_auth provider in project replaces cleanly without leaking prior host fields
    gl_dir = ws / "projects" / "gitlab-svc"
    gl_dir.mkdir(parents=True)
    (gl_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "project_name": "gitlab-svc",
                "repo_url": "https://gitlab.example.com/eng/gitlab-svc.git",
                "host": "gitlab",
                "host_auth": {
                    "provider": "gitlab",
                    "api_base_url": "https://gitlab.example.com/api/v4",
                    "namespace": "eng",
                    "repo_slug": "gitlab-svc",
                    "token_env": "GITLAB_TOKEN",
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    ctx_gl = load_workspace_project_context(ws, "gitlab-svc", env={})
    assert ctx_gl.config.host == HostKind.GITLAB
    assert ctx_gl.config.host_auth is not None
    assert ctx_gl.config.host_auth.provider == "gitlab"
    assert ctx_gl.config.host_auth.flavor is None
    assert ctx_gl.config.host_auth.project_key is None
    assert ctx_gl.config.host_auth.namespace == "eng"


def test_workspace_daemon_orchestration_concurrency_error_isolation_and_precheck(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    from forgecruise.workspace_daemon import WorkspaceDaemon, build_project_engine

    repo_a = git_repo_factory(tmp_path / "repo-alpha")
    repo_b = git_repo_factory(tmp_path / "repo-beta")
    git_cmd = ["/usr/bin/git", "-c", "core.hooksPath=/dev/null"]
    for repo in (repo_a, repo_b):
        subprocess.run([*git_cmd, "branch", "feat/work"], cwd=repo, check=True, capture_output=True)

    ws = tmp_path / "team-workspace"
    ws.mkdir()
    save_workspace_config(
        ws,
        WorkspaceConfig(
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            max_concurrent_runs=1,
        ),
    )

    for proj_id, target_repo, owner in (
        ("alpha", repo_a, "alice"),
        ("beta", repo_b, "bob"),
    ):
        proj_dir = ws / "projects" / proj_id
        proj_dir.mkdir(parents=True)
        (proj_dir / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "project_name": f"{proj_id}-svc",
                    "repo_path": str(target_repo),
                    "default_branch": "main",
                    "default_verify_cmd": f"{shlex.quote(sys.executable)} -m pytest -q",
                    "max_concurrent_runs": 2,
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        ctx = load_workspace_project_context(ws, proj_id)
        spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
        spec_store.ensure_dirs()
        s = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug=f"{proj_id}-task",
            target_branch="feat/work",
            owner=owner,
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(s.id)

    # 1. Side-effect-free inspect_pending_work aggregates across projects with project_id attached
    daemon = WorkspaceDaemon(ws, ensure_repos=False)
    pending_all = daemon.inspect_pending_work()
    assert len(pending_all) == 2
    assert {item["project_id"] for item in pending_all} == {"alpha", "beta"}

    pending_alice = daemon.inspect_pending_work(owner_filter="alice")
    assert len(pending_alice) == 1
    assert pending_alice[0]["project_id"] == "alpha"

    # Verify inspect_pending_work did not execute any runs
    for proj_id in ("alpha", "beta"):
        ctx = load_workspace_project_context(ws, proj_id)
        with RuntimeStore(ctx.runtime_db) as st:
            assert st.list_runs() == []

    # 2. Global concurrency cap (workspace.max_concurrent_runs=1) limits cycle 1 to 1 run total
    cycle1 = daemon.tick()
    assert cycle1.errors == {}
    assert len(cycle1.executed_runs) == 1
    assert cycle1.executed_runs[0].project_id == "alpha"
    assert cycle1.executed_runs[0].phase == RunPhase.MERGED

    # Cycle 2 picks up beta's remaining ready spec in its isolated RuntimeStore
    cycle2 = daemon.tick(start_index=1)
    assert cycle2.errors == {}
    assert len(cycle2.executed_runs) == 1
    assert cycle2.executed_runs[0].project_id == "beta"
    assert cycle2.executed_runs[0].phase == RunPhase.MERGED

    # 3. Per-project error isolation: failing alpha never stalls beta in the same cycle
    ctx_b = load_workspace_project_context(ws, "beta")
    spec_store_b = FilesystemSpecStore(ctx_b.specs_root, repo_root=ctx_b.control_root)
    s_b2 = spec_store_b.create_spec(
        kind=SpecKind.FIX,
        slug="beta-after-alpha-boom",
        target_branch="feat/work",
        owner="bob",
        allowed_paths=["app/"],
    )
    spec_store_b.mark_ready(s_b2.id)

    def _failing_alpha_factory(
        ctx: object,
        spec_store: FilesystemSpecStore,
        lesson_store: object,
        store: RuntimeStore,
        *,
        ensure_repo: bool = False,
    ) -> WorkflowEngine:
        from forgecruise.config import WorkspaceContext as _WsCtx
        from forgecruise.harness.lessons import FilesystemLessonStore as _LessonStore

        assert isinstance(ctx, _WsCtx)
        assert isinstance(lesson_store, _LessonStore)
        if ctx.project_id == "alpha":
            raise RuntimeError("Simulated transient failure in alpha")
        return build_project_engine(ctx, spec_store, lesson_store, store, ensure_repo=ensure_repo)

    isolated_daemon = WorkspaceDaemon(ws, engine_factory=_failing_alpha_factory, ensure_repos=False)
    res_iso = isolated_daemon.tick()
    assert "alpha" in res_iso.errors
    assert "Simulated transient failure in alpha" in res_iso.errors["alpha"]
    assert "beta" not in res_iso.errors
    assert len(res_iso.executed_runs) == 1
    assert res_iso.executed_runs[0].project_id == "beta"
    assert res_iso.executed_runs[0].spec_id == s_b2.id
    assert res_iso.executed_runs[0].phase == RunPhase.MERGED


def test_workspace_daemon_syncs_control_plane_once_per_cycle_in_git_state_mode(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forgecruise.handoff import ControlPlaneSyncer, GitStateChannel
    from forgecruise.workspace_daemon import WorkspaceDaemon

    ws = tmp_path / "git-state-ws"
    ws.mkdir()
    save_workspace_config(
        ws,
        WorkspaceConfig(
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            handoff_mode=HandoffMode.GIT_STATE,
            max_concurrent_runs=2,
        ),
    )

    for proj_id in ("alpha", "beta"):
        repo = git_repo_factory(tmp_path / f"repo-{proj_id}")
        proj_dir = ws / "projects" / proj_id
        proj_dir.mkdir(parents=True)
        (proj_dir / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "project_name": proj_id,
                    "repo_path": str(repo),
                    "default_branch": "main",
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        ctx = load_workspace_project_context(ws, proj_id)
        FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root).ensure_dirs()

    sync_calls = {"specs": 0, "state_pull": 0}

    def _fake_sync_specs(self: ControlPlaneSyncer) -> None:
        sync_calls["specs"] += 1

    def _fake_pull(self: GitStateChannel) -> None:
        sync_calls["state_pull"] += 1

    monkeypatch.setattr(ControlPlaneSyncer, "sync_specs_branch", _fake_sync_specs)
    monkeypatch.setattr(GitStateChannel, "pull", _fake_pull)

    daemon = WorkspaceDaemon(ws, ensure_repos=False)
    res = daemon.tick()
    assert res.control_plane_synced is True
    assert res.control_plane_error is None
    assert sync_calls == {"specs": 1, "state_pull": 1}


def test_workspace_daemon_respects_global_cap_when_project_already_has_active_runs(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    """When global cap is exhausted and proj_active > 0, no new slot-consuming runs may start."""
    from forgecruise.models import RunRecord, RunStage
    from forgecruise.workspace_daemon import WorkspaceDaemon

    repo_a = git_repo_factory(tmp_path / "cap-repo-alpha")
    repo_b = git_repo_factory(tmp_path / "cap-repo-beta")
    git_cmd = ["/usr/bin/git", "-c", "core.hooksPath=/dev/null"]
    for repo in (repo_a, repo_b):
        subprocess.run([*git_cmd, "branch", "feat/work"], cwd=repo, check=True, capture_output=True)

    ws = tmp_path / "cap-ws"
    ws.mkdir()
    save_workspace_config(
        ws,
        WorkspaceConfig(
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            max_concurrent_runs=2,
        ),
    )

    for proj_id, target_repo in (("alpha", repo_a), ("beta", repo_b)):
        proj_dir = ws / "projects" / proj_id
        proj_dir.mkdir(parents=True)
        (proj_dir / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "project_name": proj_id,
                    "repo_path": str(target_repo),
                    "default_branch": "main",
                    "default_verify_cmd": f"{shlex.quote(sys.executable)} -m pytest -q",
                    "max_concurrent_runs": 2,
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        ctx = load_workspace_project_context(ws, proj_id)
        spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
        spec_store.ensure_dirs()

        # Seed one already-active run in each project (total_active == 2 == ws max_concurrent_runs)
        active_spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug=f"{proj_id}-inflight",
            target_branch="feat/work",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(active_spec.id)
        with RuntimeStore(ctx.runtime_db) as st:
            st.sync_specs(spec_store.list_specs(include_archived=True))
            st.create_run(
                RunRecord(
                    id=f"run-{proj_id}-active",
                    spec_id=active_spec.id,
                    phase=RunPhase.CODING,
                    stage=RunStage.FULL,
                    branch_name=f"fc/{active_spec.id.lower()}",
                    target_branch="feat/work",
                )
            )

        # Add a second ready spec per project (proj_available == 1, but remaining_global_slots == 0)
        queued_spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug=f"{proj_id}-queued",
            target_branch="feat/work",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(queued_spec.id)

    daemon = WorkspaceDaemon(ws, ensure_repos=False)
    res = daemon.tick()
    assert res.errors == {}
    assert res.executed_runs == []

    # Confirm neither project started its queued spec while global slots are full
    for proj_id in ("alpha", "beta"):
        ctx = load_workspace_project_context(ws, proj_id)
        with RuntimeStore(ctx.runtime_db) as st:
            assert [r.id for r in st.list_runs()] == [f"run-{proj_id}-active"]


def test_workspace_api_lightweight_specs_run_phase_limit_and_resolved_harness(
    tmp_path: Path,
) -> None:
    import asyncio

    import httpx
    from forgecruise.models import RunRecord

    ws = tmp_path / "scale-ws"
    ws.mkdir()
    save_workspace_config(ws, WorkspaceConfig(runner=RunnerKind.MOCK, host=HostKind.LOCAL))

    for proj_id in ("alpha", "beta"):
        repo_dir = tmp_path / f"repo-{proj_id}"
        repo_dir.mkdir()
        p_dir = ws / "projects" / proj_id
        p_dir.mkdir(parents=True)
        (p_dir / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "project_name": f"{proj_id}-svc",
                    "repo_path": str(repo_dir),
                    "default_branch": "main",
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )

    ctx_a = load_workspace_project_context(ws, "alpha")
    ctx_b = load_workspace_project_context(ws, "beta")
    specs_a = FilesystemSpecStore(ctx_a.specs_root, repo_root=ctx_a.control_root)
    specs_b = FilesystemSpecStore(ctx_b.specs_root, repo_root=ctx_b.control_root)
    specs_a.ensure_dirs()
    specs_b.ensure_dirs()

    # Alpha: one archived merged spec that previously tripped circuit breaker + one active spec
    a_archived = specs_a.create_spec(
        kind=SpecKind.FIX,
        slug="alpha-recovered",
        owner="alice",
        allowed_paths=["src/"],
    )
    specs_a.archive_spec(a_archived.id)
    a_active = specs_a.create_spec(
        kind=SpecKind.FEAT,
        slug="alpha-live-feature",
        owner="alice",
        depends_on=[a_archived.id],
        allowed_paths=["src/"],
        spec_review=False,
    )
    specs_a.mark_ready(a_active.id)

    # Beta: one still-paused boundary spec + one live spec
    b_paused = specs_b.create_spec(
        kind=SpecKind.FIX,
        slug="beta-boundary-paused",
        owner="bob",
        allowed_paths=["pkg/"],
    )
    specs_b.mark_ready(b_paused.id)

    with RuntimeStore(ctx_a.runtime_db) as st_a, RuntimeStore(ctx_b.runtime_db) as st_b:
        st_a.create_run(
            RunRecord(
                id="run-001",
                spec_id=a_archived.id,
                phase=RunPhase.NEEDS_HUMAN,
                branch_name=f"fc/{a_archived.id}",
                target_branch="main",
                autofix_round=2,
                needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                status_reason="Verification failed in alpha suite.\nDetailed traceback...",
                started_at="2026-12-23T01:00:00Z",
                updated_at="2026-12-23T01:05:00Z",
            )
        )
        st_a.create_run(
            RunRecord(
                id="run-002",
                spec_id=a_archived.id,
                phase=RunPhase.MERGED,
                branch_name=f"fc/{a_archived.id}",
                target_branch="main",
                started_at="2026-12-23T02:00:00Z",
                updated_at="2026-12-23T02:10:00Z",
            )
        )
        st_a.create_run(
            RunRecord(
                id="run-003",
                spec_id=a_active.id,
                phase=RunPhase.VERIFYING,
                branch_name=f"fc/{a_active.id}",
                target_branch="main",
                started_at="2026-12-23T05:00:00Z",
                updated_at="2026-12-23T05:01:00Z",
            )
        )
        st_b.create_run(
            RunRecord(
                id="run-001",
                spec_id=b_paused.id,
                phase=RunPhase.NEEDS_HUMAN,
                branch_name=f"fc/{b_paused.id}",
                target_branch="main",
                needs_human_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                status_reason="Touched protected_paths without authorization: tests/test_b.py",
                started_at="2026-12-23T03:00:00Z",
                updated_at="2026-12-23T03:05:00Z",
            )
        )
        st_b.create_run(
            RunRecord(
                id="run-002",
                spec_id=b_paused.id,
                phase=RunPhase.CODING,
                branch_name=f"fc/{b_paused.id}",
                target_branch="main",
                started_at="2026-12-23T04:00:00Z",
                updated_at="2026-12-23T04:01:00Z",
            )
        )

    ws_app = create_app(ws)

    async def _exercise_workspace_extensions() -> None:
        transport = httpx.ASGITransport(app=ws_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. GET /api/specs lightweight projection across projects
            slim = (
                await client.get(
                    "/api/specs",
                    params={"include_body": "false", "include_archived": "false"},
                )
            ).json()
            assert len(slim) == 2
            assert all(not item["archived"] for item in slim)
            assert all(item["body_markdown"] == "" for item in slim)
            alpha_item = next(item for item in slim if item["project_id"] == "alpha")
            assert alpha_item["unmet_dependencies"] == []
            assert alpha_item["runs_count"] == 1
            assert alpha_item["latest_run_started_at"] == "2026-12-23T05:00:00Z"

            # Single-spec GET still returns full body even for archived spec
            archived_detail = (
                await client.get(f"/api/specs/{a_archived.id}", params={"project": "alpha"})
            ).json()
            assert archived_detail["archived"] is True
            assert archived_detail["body_markdown"].strip() != ""
            assert archived_detail["runs_count"] == 2

            # 2. GET /api/runs?phase=live&limit=... across projects
            live_all = (await client.get("/api/runs", params={"phase": "live"})).json()
            assert [(r["project_id"], r["id"]) for r in live_all] == [
                ("alpha", "run-003"),
                ("beta", "run-002"),
            ]

            live_top1 = (await client.get("/api/runs", params={"phase": "live", "limit": 1})).json()
            assert [(r["project_id"], r["id"]) for r in live_top1] == [("alpha", "run-003")]

            # Reject unknown phase cleanly with 422
            bad_phase = await client.get("/api/runs", params={"phase": "invalid_phase"})
            assert bad_phase.status_code == 422

            # 3. GET /api/harness across all projects + single project
            h_all = (await client.get("/api/harness")).json()
            t = h_all["telemetry"]
            assert t["total_runs"] == 5
            assert t["merged_runs"] == 1
            assert t["active_runs"] == 2
            assert t["needs_human_runs"] == 2
            assert t["aborted_runs"] == 0
            assert all(c["sample_title"] for c in h_all["clusters"])

            alpha_conv = next(
                s
                for s in h_all["suggestions"]
                if s["title"].startswith("[alpha]") and s["category"] == "convergence"
            )
            assert alpha_conv["resolved"] is True
            assert alpha_conv["severity"] == "low"

            beta_boundary = next(
                s
                for s in h_all["suggestions"]
                if s["title"].startswith("[beta]") and s["category"] == "boundary"
            )
            assert beta_boundary["resolved"] is False

            # Single-project ?project=alpha harness matches resolved status too
            h_alpha = (await client.get("/api/harness", params={"project": "alpha"})).json()
            assert h_alpha["telemetry"]["active_runs"] == 1
            alpha_single_conv = next(
                s for s in h_alpha["suggestions"] if s["category"] == "convergence"
            )
            assert alpha_single_conv["resolved"] is True

    asyncio.run(_exercise_workspace_extensions())


def test_workspace_daemon_reconcile_interrupted_runs_respects_orchestrator_lock(
    tmp_path: Path, git_repo_factory: Callable[[Path], Path]
) -> None:
    """`WorkspaceDaemon.reconcile_interrupted_runs()` skips locked projects without mutating DB."""
    from forgecruise.models import RunRecord
    from forgecruise.scheduler import ProcessFileLock
    from forgecruise.workspace_daemon import WorkspaceDaemon

    ws_root = tmp_path / "ws-reconcile-lock"
    ws_root.mkdir()
    save_workspace_config(ws_root, WorkspaceConfig(runner=RunnerKind.MOCK, host=HostKind.LOCAL))

    repo_a = git_repo_factory(tmp_path / "repo-a")
    repo_b = git_repo_factory(tmp_path / "repo-b")
    for proj_id, repo_dir in (("alpha", repo_a), ("beta", repo_b)):
        proj_dir = ws_root / "projects" / proj_id
        proj_dir.mkdir(parents=True, exist_ok=True)
        (proj_dir / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "project_name": proj_id,
                    "repo_path": str(repo_dir),
                    "default_branch": "main",
                    "host": "local",
                    "runner": "mock",
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )

    ctx_a = load_workspace_project_context(ws_root, "alpha")
    ctx_b = load_workspace_project_context(ws_root, "beta")

    for ctx, run_id in ((ctx_a, "run-alpha-int"), (ctx_b, "run-beta-int")):
        ctx.state_dir.mkdir(parents=True, exist_ok=True)
        with RuntimeStore(ctx.runtime_db) as store:
            store.create_run(
                RunRecord(
                    id=run_id,
                    spec_id="FIX-001",
                    phase=RunPhase.CODING,
                    branch_name="fc/FIX-001-int",
                    target_branch="main",
                )
            )

    daemon = WorkspaceDaemon(ws_root, ensure_repos=False)
    with ProcessFileLock(ctx_a.state_dir / "orchestrator.lock", mode="daemon"):
        recovered, errors = daemon.reconcile_interrupted_runs()

    # Alpha is reported as contended and its DB row remains untouched (still CODING)
    assert "alpha" in errors
    assert "already running" in errors["alpha"]
    assert "beta" not in errors
    assert [r.id for r in recovered] == ["run-beta-int"]
    assert recovered[0].project_id == "beta"

    with RuntimeStore(ctx_a.runtime_db, read_only=True) as store_a:
        run_a = store_a.get_run("run-alpha-int")
        assert run_a is not None and run_a.phase == RunPhase.CODING
    with RuntimeStore(ctx_b.runtime_db, read_only=True) as store_b:
        run_b = store_b.get_run("run-beta-int")
        assert run_b is not None and run_b.phase == RunPhase.ABORTED


def test_workspace_daemon_targeted_bitbucket_server_webhook_and_owner_notification(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-project WorkspaceDaemon routes Bitbucket Server SSH/SCM hints & delivers spec_owner."""
    import hashlib
    import hmac
    import http.client

    from forgecruise.config import local_overrides_path
    from forgecruise.ports import NotificationEvent
    from forgecruise.runners.mock import MockScenario
    from forgecruise.workspace_daemon import WorkspaceDaemon

    ws_root = tmp_path / "ws-targeted-wh"
    ws_root.mkdir()
    save_workspace_config(
        ws_root,
        WorkspaceConfig(
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            max_concurrent_runs=2,
        ),
    )

    repo_a = git_repo_factory(tmp_path / "repo-alpha")
    repo_b = git_repo_factory(tmp_path / "repo-beta")
    for proj_id, repo_dir, remote_url in (
        ("alpha", repo_a, "https://bitbucket.internal/scm/ENG/alpha.git"),
        ("beta", repo_b, "https://bitbucket.internal/scm/ENG/beta.git"),
    ):
        proj_dir = ws_root / "projects" / proj_id
        proj_dir.mkdir(parents=True, exist_ok=True)
        (proj_dir / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "project_name": proj_id,
                    "repo_path": str(repo_dir),
                    "repo_url": remote_url,
                    "default_branch": "main",
                    "protected_branches": [],
                    "default_verify_cmd": f"{sys.executable} -c 'print(1)'",
                    "host": "local",
                    "runner": "mock",
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )

    secret = "bb-server-ws-secret"
    local_overrides_path(ws_root).write_text(
        yaml.safe_dump(
            {
                "webhook_trigger": {
                    "enabled": True,
                    "provider": "bitbucket_server",
                    "secret_env": "FC_TEST_BB_WH_SECRET",
                    "bind_host": "127.0.0.1",
                    "bind_port": 0,
                    "debounce_sec": 0.0,
                }
            }
        ),
        encoding="utf-8",
    )

    class _RecordingNotifier:
        def __init__(self) -> None:
            self.events: list[NotificationEvent] = []

        def notify(self, event: NotificationEvent) -> None:
            self.events.append(event)

        def close(self, timeout_sec: float = 5.0) -> None:
            pass

    polled_projects: list[str] = []
    wh_port_box: list[int] = []
    alpha_spec_store_box: list[FilesystemSpecStore] = []

    def _custom_factory(ctx, spec_store, lesson_store, store, ensure_repo=False):  # type: ignore[no-untyped-def]
        if ctx.project_id == "alpha":
            alpha_spec_store_box.append(spec_store)
        runner = MockRunner(
            scenarios={"FIX-001": MockScenario(initial_files={"app/a.py": "A = 1\n"})}
        )
        sandbox = GitWorktreeSandbox(
            ctx.target_repo,
            protected_paths=ctx.config.protected_paths,
            worktrees_root=ctx.worktrees_dir,
            state_dir=ctx.state_dir,
            project_id=ctx.project_id,
        )
        host = LocalGitAdapter(ctx.target_repo, store)
        eng = WorkflowEngine(
            repo_root=ctx.target_repo,
            config=ctx.config,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=runner,
            host=host,
            project_id=ctx.project_id,
        )
        orig_poll = eng.poll_approved_prs

        def _wrapped_poll(*args, **kwargs):  # type: ignore[no-untyped-def]
            polled_projects.append(ctx.project_id or "")
            return orig_poll(*args, **kwargs)

        eng.poll_approved_prs = _wrapped_poll  # type: ignore[method-assign]
        return eng

    notifier = _RecordingNotifier()

    def _on_ready(sched) -> None:  # type: ignore[no-untyped-def]
        wait_step = sched._wait_step

        def _send_after_cycle1(*args, **kwargs):  # type: ignore[no-untyped-def]
            wh = sched._webhook_server
            assert wh is not None and wh.is_running
            wh_port_box.append(wh.bound_port)

            # Create an owned ready Spec on alpha BEFORE sending targeted webhook
            spec = alpha_spec_store_box[0].create_spec(
                kind=SpecKind.FIX,
                slug="owned-alpha-fix",
                title="Owned fix on alpha",
                target_branch="main",
                allowed_paths=["app/a.py"],
                owner="alice",
            )
            alpha_spec_store_box[0].mark_ready(spec.id)

            # Bitbucket Server webhook using SSH :7999 URL matching HTTPS /scm/ repo_url!
            body = json.dumps(
                {
                    "pullRequest": {
                        "toRef": {
                            "repository": {
                                "slug": "alpha",
                                "project": {"key": "ENG"},
                                "links": {
                                    "clone": [
                                        {
                                            "href": "ssh://git@bitbucket.internal:7999/eng/alpha.git",
                                            "name": "ssh",
                                        }
                                    ]
                                },
                            }
                        }
                    }
                }
            ).encode("utf-8")
            sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
            conn = http.client.HTTPConnection("127.0.0.1", wh.bound_port, timeout=5.0)
            try:
                conn.request(
                    "POST",
                    "/webhook",
                    body=body,
                    headers={"X-Hub-Signature": sig, "X-Event-Key": "pr:approved"},
                )
                assert conn.getresponse().status == 202
            finally:
                conn.close()

            wait_step(*args, **kwargs)

        monkeypatch.setattr(sched, "_wait_step", _send_after_cycle1)

    monkeypatch.setenv("FC_TEST_BB_WH_SECRET", secret)
    daemon = WorkspaceDaemon(
        ws_root,
        engine_factory=_custom_factory,
        ensure_repos=False,
        env={**os.environ, "FC_TEST_BB_WH_SECRET": secret},
    )
    summary, skipped, _reason = daemon.run_forever(
        interval=10.0,
        max_cycles=2,
        reconcile=False,
        on_scheduler_ready=_on_ready,
        notifier=notifier,
    )
    assert skipped is False
    assert summary.cycles == 2
    # Cycle 1 polled both alpha & beta; Cycle 2 (targeted webhook) polled ONLY alpha!
    assert len(polled_projects) == 3
    assert set(polled_projects[:2]) == {"alpha", "beta"}
    assert polled_projects[2] == "alpha"
    # Alpha's owned spec merged and emitted a run.merged NotificationEvent with spec_owner="alice"
    merged_events = [ev for ev in notifier.events if ev.event_type == "run.merged"]
    assert len(merged_events) == 1
    assert merged_events[0].project_id == "alpha"
    assert merged_events[0].spec_id == "FIX-001"
    assert merged_events[0].spec_owner == "alice"


def _extract_backtick_path(output: str, marker: str) -> str:
    """Extract the path printed inside backticks immediately following `marker` on one line."""
    for line in output.splitlines():
        if marker in line:
            after = line.split(marker, 1)[1]
            start = after.index("`") + 1
            end = after.index("`", start)
            return after[start:end]
    raise AssertionError(f"Marker {marker!r} not found in CLI output:\n{output}")


def test_cli_spec_display_paths_openable_across_multi_project_and_single_repo_cwds(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `spec new`/`show`/`promote` print cwd-openable paths while `--json` stays relative."""
    from forgecruise.cli.main import _format_spec_display_path

    # Multi-project workspace with custom `projects_dir` (never hardcoding `projects/`)
    custom_projects_dir = "custom-services"
    ws = tmp_path / "engineering-specs"
    ws.mkdir()
    save_workspace_config(
        ws,
        WorkspaceConfig(
            projects_dir=custom_projects_dir,
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
        ),
    )

    repo_alpha = git_repo_factory(tmp_path / "repo-alpha")
    repo_beta = git_repo_factory(tmp_path / "repo-beta")
    for proj_id, repo_dir in (("alpha", repo_alpha), ("beta", repo_beta)):
        proj_dir = ws / custom_projects_dir / proj_id
        proj_dir.mkdir(parents=True)
        (proj_dir / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "project_name": f"{proj_id}-service",
                    "repo_path": str(repo_dir),
                    "default_branch": "main",
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )

    narrow_env = {"COLUMNS": "60"}

    # 1. From workspace root: two projects with identical FEAT-001 IDs/slugs print distinct
    #    openable `<projects_dir>/<project>/specs/...` paths without Rich line wrapping.
    monkeypatch.chdir(ws)
    created_paths: dict[str, str] = {}
    for proj_id in ("alpha", "beta"):
        new_res = cli_runner.invoke(
            app,
            ["spec", "new", "feat", "shared-feature", "-p", proj_id],
            env=narrow_env,
        )
        assert new_res.exit_code == 0, new_res.stdout
        new_path = _extract_backtick_path(new_res.stdout, " at ")
        expected_rel = (
            f"{custom_projects_dir}/{proj_id}/specs/active/FEAT-001-shared-feature/spec.md"
        )
        assert new_path == expected_rel
        assert (Path.cwd() / new_path).resolve() == (ws / expected_rel).resolve()
        assert (Path.cwd() / new_path).is_file()
        created_paths[proj_id] = new_path

        show_res = cli_runner.invoke(
            app,
            ["spec", "show", "FEAT-001", "-p", proj_id],
            env=narrow_env,
        )
        assert show_res.exit_code == 0, show_res.stdout
        show_path = _extract_backtick_path(show_res.stdout, "File: ")
        assert show_path == expected_rel
        assert (Path.cwd() / show_path).is_file()

        promo_res = cli_runner.invoke(
            app,
            ["spec", "promote", "feat/shared-track", "--into", "main", "-p", proj_id],
            env=narrow_env,
        )
        assert promo_res.exit_code == 0, promo_res.stdout
        promo_path = _extract_backtick_path(promo_res.stdout, " at ")
        expected_promo_rel = (
            f"{custom_projects_dir}/{proj_id}/specs/active/"
            "PROMOTE-001-promote-feat-shared-track-to-main/spec.md"
        )
        assert promo_path == expected_promo_rel
        assert (Path.cwd() / promo_path).resolve() == (ws / expected_promo_rel).resolve()
        assert (Path.cwd() / promo_path).is_file()

    assert created_paths["alpha"] != created_paths["beta"]

    # 2. Nested cwds inside a project directory print relative openable paths from that cwd
    alpha_dir = ws / custom_projects_dir / "alpha"
    monkeypatch.chdir(alpha_dir)
    show_in_proj = cli_runner.invoke(app, ["spec", "show", "FEAT-001"], env=narrow_env)
    assert show_in_proj.exit_code == 0, show_in_proj.stdout
    in_proj_path = _extract_backtick_path(show_in_proj.stdout, "File: ")
    assert in_proj_path == "specs/active/FEAT-001-shared-feature/spec.md"
    assert (Path.cwd() / in_proj_path).resolve() == (
        alpha_dir / "specs/active/FEAT-001-shared-feature/spec.md"
    ).resolve()

    # Sibling project selected from inside alpha prints a valid relative path to beta
    show_sibling = cli_runner.invoke(
        app, ["spec", "show", "FEAT-001", "-p", "beta"], env=narrow_env
    )
    assert show_sibling.exit_code == 0, show_sibling.stdout
    sibling_path = _extract_backtick_path(show_sibling.stdout, "File: ")
    assert sibling_path == "../beta/specs/active/FEAT-001-shared-feature/spec.md"
    assert (Path.cwd() / sibling_path).resolve() == (
        ws / custom_projects_dir / "beta" / "specs/active/FEAT-001-shared-feature/spec.md"
    ).resolve()

    # Deeper nested directory inside project (`specs/`)
    monkeypatch.chdir(alpha_dir / "specs")
    show_nested = cli_runner.invoke(app, ["spec", "show", "FEAT-001"], env=narrow_env)
    assert show_nested.exit_code == 0, show_nested.stdout
    nested_path = _extract_backtick_path(show_nested.stdout, "File: ")
    assert nested_path == "active/FEAT-001-shared-feature/spec.md"
    assert (Path.cwd() / nested_path).resolve() == (
        alpha_dir / "specs/active/FEAT-001-shared-feature/spec.md"
    ).resolve()

    # 3. External cwd via `--path` and via `FORGECRUISE_WORKSPACE` hint prints absolute path
    outside_dir = tmp_path / "external-caller"
    outside_dir.mkdir()
    monkeypatch.chdir(outside_dir)

    expected_alpha_abs = str(
        (
            ws / custom_projects_dir / "alpha" / "specs/active/FEAT-001-shared-feature/spec.md"
        ).resolve()
    )
    ext_show = cli_runner.invoke(
        app,
        ["spec", "show", "FEAT-001", "--path", str(ws), "-p", "alpha"],
        env=narrow_env,
    )
    assert ext_show.exit_code == 0, ext_show.stdout
    ext_show_path = _extract_backtick_path(ext_show.stdout, "File: ")
    assert ext_show_path == expected_alpha_abs
    assert ".." not in Path(ext_show_path).parts
    assert Path(ext_show_path).is_file()

    ext_new = cli_runner.invoke(
        app,
        ["spec", "new", "fix", "external-create", "--path", str(ws), "-p", "alpha"],
        env=narrow_env,
    )
    assert ext_new.exit_code == 0, ext_new.stdout
    ext_new_path = _extract_backtick_path(ext_new.stdout, " at ")
    assert ext_new_path == str(
        (
            ws / custom_projects_dir / "alpha" / "specs/active/FIX-001-external-create/spec.md"
        ).resolve()
    )
    assert Path(ext_new_path).is_file()

    ext_promo = cli_runner.invoke(
        app,
        [
            "spec",
            "promote",
            "feat/external-track",
            "--into",
            "main",
            "--path",
            str(ws),
            "-p",
            "alpha",
        ],
        env=narrow_env,
    )
    assert ext_promo.exit_code == 0, ext_promo.stdout
    ext_promo_path = _extract_backtick_path(ext_promo.stdout, " at ")
    assert ext_promo_path == str(
        (
            ws
            / custom_projects_dir
            / "alpha"
            / "specs/active/PROMOTE-002-promote-feat-external-track-to-main/spec.md"
        ).resolve()
    )
    assert Path(ext_promo_path).is_file()

    # Workspace hint (`FORGECRUISE_WORKSPACE`) smoke check from outside workspace
    hint_show = cli_runner.invoke(
        app,
        ["spec", "show", "FEAT-001", "-p", "alpha"],
        env={**narrow_env, ENV_WORKSPACE: str(ws)},
    )
    assert hint_show.exit_code == 0, hint_show.stdout
    assert _extract_backtick_path(hint_show.stdout, "File: ") == expected_alpha_abs

    # 4. `--json` payloads keep `file_path` strictly project-relative across new/show/promote
    monkeypatch.chdir(ws)
    json_new = cli_runner.invoke(
        app,
        ["spec", "new", "fix", "json-relative", "-p", "beta", "--json"],
    )
    assert json_new.exit_code == 0, json_new.stdout
    json_new_data = json.loads(json_new.stdout)
    assert json_new_data["file_path"] == "specs/active/FIX-001-json-relative/spec.md"

    json_show = cli_runner.invoke(
        app,
        ["spec", "show", json_new_data["id"], "-p", "beta", "--json"],
    )
    assert json_show.exit_code == 0, json_show.stdout
    assert json.loads(json_show.stdout)["file_path"] == "specs/active/FIX-001-json-relative/spec.md"

    json_promo = cli_runner.invoke(
        app,
        ["spec", "promote", "feat/json-track", "--into", "main", "-p", "beta", "--json"],
    )
    assert json_promo.exit_code == 0, json_promo.stdout
    assert (
        json.loads(json_promo.stdout)["file_path"]
        == "specs/active/PROMOTE-002-promote-feat-json-track-to-main/spec.md"
    )

    # 5. Single-repo root output remains `specs/active/...`
    single_repo = git_repo_factory(tmp_path / "single-repo-display")
    init_res = cli_runner.invoke(app, ["init", "--path", str(single_repo), "--json"])
    assert init_res.exit_code == 0, init_res.stdout
    monkeypatch.chdir(single_repo)

    single_new = cli_runner.invoke(app, ["spec", "new", "feat", "single-feature"], env=narrow_env)
    assert single_new.exit_code == 0, single_new.stdout
    assert (
        _extract_backtick_path(single_new.stdout, " at ")
        == "specs/active/FEAT-001-single-feature/spec.md"
    )

    single_show = cli_runner.invoke(app, ["spec", "show", "FEAT-001"], env=narrow_env)
    assert single_show.exit_code == 0, single_show.stdout
    assert (
        _extract_backtick_path(single_show.stdout, "File: ")
        == "specs/active/FEAT-001-single-feature/spec.md"
    )

    single_promo = cli_runner.invoke(
        app,
        ["spec", "promote", "feat/single-track", "--into", "main"],
        env=narrow_env,
    )
    assert single_promo.exit_code == 0, single_promo.stdout
    assert (
        _extract_backtick_path(single_promo.stdout, " at ")
        == "specs/active/PROMOTE-001-promote-feat-single-track-to-main/spec.md"
    )

    # 6. Helper preserves empty and already-absolute file_path values verbatim
    ctx_alpha = load_workspace_project_context(ws, "alpha")
    assert _format_spec_display_path(ctx_alpha, "") == ""
    already_abs = str(tmp_path / "already-absolute" / "spec.md")
    assert _format_spec_display_path(ctx_alpha, already_abs) == already_abs
