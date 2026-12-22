"""Unit tests for worktree sandbox hook disabling, environment sanitization, and path guards."""

from __future__ import annotations

import os
import sqlite3
import stat
import subprocess
from pathlib import Path

import pytest
from forgecruise.config import load_config, specs_root_path
from forgecruise.models import (
    PRMetadata,
    RunStage,
    SpecKind,
    embed_pr_metadata,
    parse_pr_metadata,
    serialize_pr_metadata,
)
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import (
    GitWorktreeSandbox,
    WorkspaceError,
    build_sanitized_env,
    evaluate_path_boundaries,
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


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def test_sandbox_checkout_existing_branch_snapshot_and_ade_hooks(tmp_path: Path) -> None:
    bare_origin = tmp_path / "origin.git"
    subprocess.run(
        ["/usr/bin/git", "init", "--bare", "-b", "main", str(bare_origin)],
        check=True,
        capture_output=True,
    )

    host_a = tmp_path / "host-a"
    subprocess.run(
        ["/usr/bin/git", "clone", str(bare_origin), str(host_a)],
        check=True,
        capture_output=True,
    )
    _git(host_a, "config", "user.name", "Host A")
    _git(host_a, "config", "user.email", "a@forgecruise.local")
    (host_a / "app").mkdir()
    (host_a / "app" / "core.py").write_text("X = 1\n", encoding="utf-8")
    _git(host_a, "add", ".")
    _git(host_a, "commit", "-m", "chore: init")
    base_main_sha = _git(host_a, "rev-parse", "HEAD")
    _git(host_a, "push", "-u", "origin", "main")

    # Create remote feature branch from base_main_sha
    _git(host_a, "checkout", "-b", "fc/FEAT-004-demo")
    (host_a / "app" / "core.py").write_text("X = 2\n", encoding="utf-8")
    _git(host_a, "add", ".")
    _git(host_a, "commit", "-m", "feat: update X")
    branch_tip = _git(host_a, "rev-parse", "HEAD")
    _git(host_a, "push", "-u", "origin", "fc/FEAT-004-demo")

    # Advance main independently so merge-base differs from HEAD of main
    _git(host_a, "checkout", "main")
    (host_a / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(host_a, "add", "README.md")
    _git(host_a, "commit", "-m", "docs: add readme")
    _git(host_a, "push", "origin", "main")

    # Host B checks out existing remote branch and verifies merge-base & snapshot integrity
    host_b = tmp_path / "host-b"
    subprocess.run(
        ["/usr/bin/git", "clone", str(bare_origin), str(host_b)],
        check=True,
        capture_output=True,
    )
    sandbox = GitWorktreeSandbox(host_b, protected_paths=["tests/"])
    wt_path, merge_base = sandbox.checkout_existing_branch("FEAT-004", "fc/FEAT-004-demo", "main")
    try:
        assert merge_base == base_main_sha
        assert sandbox.resolve_base_sha(wt_path, "main") == base_main_sha
        assert sandbox.get_head_sha(wt_path) == branch_tip

        # Snapshot digest is deterministic and sensitive to tracked, staged, & untracked changes
        snap_clean = sandbox.snapshot_worktree_state(wt_path)
        assert snap_clean == sandbox.snapshot_worktree_state(wt_path)

        untracked = wt_path / "app" / "temp_note.txt"
        untracked.write_text("rogue reviewer edit\n", encoding="utf-8")
        snap_untracked = sandbox.snapshot_worktree_state(wt_path)
        assert snap_untracked != snap_clean
        untracked.unlink()
        assert sandbox.snapshot_worktree_state(wt_path) == snap_clean

        (wt_path / "app" / "core.py").write_text("X = 999\n", encoding="utf-8")
        snap_modified = sandbox.snapshot_worktree_state(wt_path)
        assert snap_modified != snap_clean
        (wt_path / "app" / "core.py").write_text("X = 2\n", encoding="utf-8")
        assert sandbox.snapshot_worktree_state(wt_path) == snap_clean

        # Default ADE-agnostic hooks are safe no-ops / empty dict in GitWorktreeSandbox
        sandbox.report_worktree_status(wt_path, status="in_review", comment="checking")
        sandbox.attach_worktree_reference(wt_path, url="https://example.com/pr/1")
        assert sandbox.get_worktree_metadata(wt_path) == {}
    finally:
        sandbox.cleanup_worktree(wt_path)

    with pytest.raises(WorkspaceError, match="does not exist"):
        sandbox.checkout_existing_branch("FEAT-404", "fc/DOES-NOT-EXIST", "main")


def test_pr_metadata_serialize_parse_and_embed_roundtrip() -> None:
    meta = PRMetadata(
        spec_id="feat-004",
        spec_sha="abc123def456",
        owner="dennis",
        dispatch_host="laptop-01",
        dispatch_rounds=1,
        coding_ms=4200,
        lessons_used=["LES-001", "LES-002"],
        review_profile="codex:default",
        verify_profile="pytest -q",
    )
    comment = serialize_pr_metadata(meta)
    assert comment.startswith("<!-- forgecruise:v1 {")
    assert comment.endswith("} -->")

    parsed = parse_pr_metadata(f"Some PR description\n\n{comment}\n")
    assert parsed is not None
    assert parsed.spec_id == "FEAT-004"
    assert parsed.spec_sha == "abc123def456"
    assert parsed.owner == "dennis"
    assert parsed.dispatch_host == "laptop-01"
    assert parsed.dispatch_rounds == 1
    assert parsed.coding_ms == 4200
    assert parsed.lessons_used == ["LES-001", "LES-002"]
    assert parsed.review_profile == "codex:default"
    assert parsed.verify_profile == "pytest -q"

    # Embedding is idempotent and replaces existing metadata block cleanly
    embedded = embed_pr_metadata("Header body", meta)
    updated_meta = meta.model_copy(update={"dispatch_rounds": 2})
    replaced = embed_pr_metadata(embedded, updated_meta)
    assert replaced.count("forgecruise:v1") == 1
    reparsed = parse_pr_metadata(replaced)
    assert reparsed is not None and reparsed.dispatch_rounds == 2

    # Missing or malformed metadata returns None without raising
    assert parse_pr_metadata("") is None
    assert parse_pr_metadata("No metadata here") is None
    assert parse_pr_metadata("<!-- forgecruise:v1 {not-json} -->") is None


def test_runtime_store_migrates_legacy_runs_table_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_runtime.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE runs (
            id TEXT PRIMARY KEY,
            spec_id TEXT NOT NULL,
            phase TEXT NOT NULL,
            branch_name TEXT NOT NULL,
            target_branch TEXT NOT NULL,
            worktree_path TEXT,
            base_sha TEXT,
            head_sha TEXT,
            autofix_round INTEGER NOT NULL DEFAULT 0,
            max_autofix_rounds INTEGER NOT NULL DEFAULT 2,
            pr_number INTEGER,
            pr_url TEXT,
            pr_approved INTEGER NOT NULL DEFAULT 0,
            merge_sha TEXT,
            needs_human_gate TEXT,
            status_reason TEXT NOT NULL DEFAULT '',
            suggested_cli TEXT,
            lessons_used_json TEXT NOT NULL DEFAULT '[]',
            changed_files_json TEXT NOT NULL DEFAULT '[]',
            coding_ms INTEGER NOT NULL DEFAULT 0,
            review_ms INTEGER NOT NULL DEFAULT 0,
            autofix_ms INTEGER NOT NULL DEFAULT 0,
            verify_ms INTEGER NOT NULL DEFAULT 0,
            started_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            finished_at TEXT
        )
        """
    )
    conn.execute(
        """
        INSERT INTO runs (
            id, spec_id, phase, branch_name, target_branch, started_at, updated_at
        ) VALUES (
            'run-001', 'FEAT-001', 'merged', 'fc/FEAT-001-legacy', 'main',
            '2026-01-01T00:00:00Z', '2026-01-01T00:05:00Z'
        )
        """
    )
    conn.commit()
    conn.close()

    with RuntimeStore(db_path) as store:
        migrated = store.get_run("run-001")
        assert migrated is not None
        assert migrated.stage == RunStage.FULL
        assert migrated.executor_host is None
        assert migrated.ade_provider is None
        assert migrated.ade_workspace_ref is None
        assert migrated.coding_session_ref is None
