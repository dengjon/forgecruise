"""Unit tests for worktree sandbox hook disabling, environment sanitization, and path guards."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from forgecruise.config import load_config, specs_root_path
from forgecruise.models import SpecKind
from forgecruise.specs import FilesystemSpecStore
from forgecruise.workspace import (
    GitWorktreeSandbox,
    build_sanitized_env,
    evaluate_path_boundaries,
    match_repo_path_rule,
)


def test_build_sanitized_env_strips_tokens_and_ssh_sockets() -> None:
    dirty = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/tmp/fake-home",
        "GH_TOKEN": "ghp_secret_value",
        "GITHUB_TOKEN": "ghs_secret_value",
        "OPENAI_API_KEY": "sk-secret",
        "SSH_AUTH_SOCK": "/tmp/ssh-agent.sock",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "GIT_DIR": "/tmp/override-git",
        "FORGECRUISE_GITHUB_APP_PRIVATE_KEY": "secret-pem",
        "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_B64": "c2VjcmV0LXBlbQ==",
        "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_PATH": "/tmp/bot.pem",
    }
    clean = build_sanitized_env(dirty)

    assert "GH_TOKEN" not in clean
    assert "GITHUB_TOKEN" not in clean
    assert "OPENAI_API_KEY" not in clean
    assert "SSH_AUTH_SOCK" not in clean
    assert "AWS_SECRET_ACCESS_KEY" not in clean
    assert "GIT_DIR" not in clean
    assert "FORGECRUISE_GITHUB_APP_PRIVATE_KEY" not in clean
    assert "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_B64" not in clean
    assert "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_PATH" not in clean
    assert clean["GIT_TERMINAL_PROMPT"] == "0"
    assert clean["HOME"] == "/tmp/fake-home"


def test_evaluate_path_boundaries_protected_and_allowed_rules() -> None:
    protected = ["tests/", ".github/", ".forgecruise/"]

    # Clean edit inside allowed_paths
    clean = evaluate_path_boundaries(
        changed_files=["app/service.py", "app/sub/helper.py"],
        protected_paths=protected,
        allowed_paths=["app/**"],
        authorized_protected_paths=[],
    )
    assert clean.passed is True

    # Unauthorized edit inside tests/
    blocked_test = evaluate_path_boundaries(
        changed_files=["app/service.py", "tests/test_service.py"],
        protected_paths=protected,
        allowed_paths=["app/"],
        authorized_protected_paths=[],
    )
    assert blocked_test.passed is False
    assert blocked_test.unauthorized_protected == ["tests/test_service.py"]

    # Explicit human opt-in for one specific protected file
    opted_in = evaluate_path_boundaries(
        changed_files=["app/service.py", "tests/test_service.py"],
        protected_paths=protected,
        allowed_paths=["app/"],
        authorized_protected_paths=["tests/test_service.py"],
    )
    assert opted_in.passed is True

    # Escape outside allowed_paths (without touching protected_paths)
    escaped = evaluate_path_boundaries(
        changed_files=["app/service.py", "scripts/deploy.sh"],
        protected_paths=protected,
        allowed_paths=["app/"],
        authorized_protected_paths=[],
    )
    assert escaped.passed is False
    assert escaped.outside_allowed == ["scripts/deploy.sh"]


def test_evaluate_path_boundaries_preserves_leading_dot_paths() -> None:
    protected = ["tests/", ".github/", ".forgecruise/"]

    assert match_repo_path_rule(".github/workflows/ci.yml", ".github/") is True
    assert match_repo_path_rule("./.github/workflows/ci.yml", ".github/workflows/ci.yml") is True
    assert match_repo_path_rule("github/workflows/ci.yml", ".github/") is False

    # Security invariant: dotfiles/dotdirs must NEVER bypass protected_paths when allowed_paths=[]
    blocked = evaluate_path_boundaries(
        changed_files=[".github/workflows/ci.yml", ".forgecruise/config.yaml"],
        protected_paths=protected,
        allowed_paths=[],
        authorized_protected_paths=[],
    )
    assert blocked.passed is False
    assert blocked.changed_files == [".forgecruise/config.yaml", ".github/workflows/ci.yml"]
    assert blocked.unauthorized_protected == [
        ".forgecruise/config.yaml",
        ".github/workflows/ci.yml",
    ]

    # Authorized dot-prefixed protected path must pass cleanly (including leading './')
    authorized = evaluate_path_boundaries(
        changed_files=["forgecruise/engine.py", "./.github/workflows/ci.yml"],
        protected_paths=protected,
        allowed_paths=["forgecruise/engine.py"],
        authorized_protected_paths=[".github/workflows/ci.yml"],
    )
    assert authorized.passed is True
    assert authorized.changed_files == [".github/workflows/ci.yml", "forgecruise/engine.py"]
    assert authorized.unauthorized_protected == []
    assert authorized.outside_allowed == []


def test_worktree_sandbox_disables_git_hooks_and_sanitizes_verify_env(
    temp_repo: Path, monkeypatch: object
) -> None:
    _ = monkeypatch
    # Install a hostile pre-commit hook in the repository that would create a marker & fail
    hook_marker = temp_repo / "HOOK_EXECUTED"
    hooks_dir = temp_repo / ".git" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    pre_commit = hooks_dir / "pre-commit"
    pre_commit.write_text(
        f"#!/bin/sh\ntouch {hook_marker}\nexit 1\n",
        encoding="utf-8",
    )
    pre_commit.chmod(pre_commit.stat().st_mode | stat.S_IEXEC)

    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="safe-hook-test",
        title="Verify hooks are disabled",
        allowed_paths=["app/"],
    )

    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    worktree_path, base_sha = sandbox.prepare_worktree(spec.id, "fc/FIX-001-safe-hook-test", "main")

    try:
        (worktree_path / "app" / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")
        pre_commit_check = sandbox.check_path_boundaries(worktree_path, base_sha, spec)
        assert pre_commit_check.passed is True
        assert pre_commit_check.changed_files == ["app/feature.py"]

        head_sha = sandbox.commit_all(worktree_path, "fix: add feature value")
        assert len(head_sha) == 40
        assert not hook_marker.exists()

        # Verify sensitive env vars do not leak into verify_cmd subprocess
        old_token = os.environ.get("GH_TOKEN")
        os.environ["GH_TOKEN"] = "ghp_should_not_leak"
        try:
            verify_res = sandbox.run_verify(
                worktree_path,
                "python3 -c \"import os, sys; sys.exit(1 if 'GH_TOKEN' in os.environ else 0)\"",
            )
        finally:
            if old_token is None:
                os.environ.pop("GH_TOKEN", None)
            else:
                os.environ["GH_TOKEN"] = old_token

        assert verify_res.succeeded is True
    finally:
        sandbox.cleanup_worktree(worktree_path)
        assert not worktree_path.exists()
