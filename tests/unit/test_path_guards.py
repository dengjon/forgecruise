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
    CodingRequest,
    CodingResult,
    ReviewRequest,
    ReviewResult,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecKind,
)
from forgecruise.ports import WorkspaceSandbox
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import (
    GitWorktreeSandbox,
    WorkspaceError,
    build_sanitized_env,
    evaluate_path_boundaries,
    match_repo_path_rule,
)
from pydantic import ValidationError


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


def _git_no_hooks(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def test_sandbox_checkout_existing_branch_resolve_base_sha_and_ade_hooks(
    temp_repo: Path,
) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    assert isinstance(sandbox, WorkspaceSandbox)

    # Create a dispatch branch with a commit and simulate origin/<branch> ahead of local
    branch_name = "fc/FEAT-004-existing-branch"
    initial_wt, initial_base = sandbox.prepare_worktree("FEAT-004-INIT", branch_name, "main")
    try:
        (initial_wt / "app" / "stage1.py").write_text("STAGE = 1\n", encoding="utf-8")
        commit1 = sandbox.commit_all(initial_wt, "feat: stage 1")
        (initial_wt / "app" / "stage2.py").write_text("STAGE = 2\n", encoding="utf-8")
        commit2 = sandbox.commit_all(initial_wt, "feat: stage 2")

        # Verify get_diff_between and snapshot_worktree_state remain intact
        delta_diff, delta_files = sandbox.get_diff_between(initial_wt, commit1, commit2)
        assert delta_files == ["app/stage2.py"]
        assert "STAGE = 2" in delta_diff
        snap1 = sandbox.snapshot_worktree_state(initial_wt)
        assert len(snap1) == 64
    finally:
        sandbox.cleanup_worktree(initial_wt)

    # Point origin/<branch> at commit2 and rewind local branch to commit1 (simulating remote fetch)
    _git_no_hooks(temp_repo, "update-ref", f"refs/remotes/origin/{branch_name}", commit2)
    _git_no_hooks(temp_repo, "branch", "-f", branch_name, commit1)

    # Advance main so target_branch moves ahead, while merge-base stays initial_base
    (temp_repo / "app" / "main_advance.py").write_text("MAIN = True\n", encoding="utf-8")
    _git_no_hooks(temp_repo, "add", "app/main_advance.py")
    _git_no_hooks(temp_repo, "commit", "-m", "chore: advance main")

    wt_path, merge_base = sandbox.checkout_existing_branch("FEAT-004", branch_name, "main")
    try:
        assert merge_base == initial_base
        assert sandbox.get_head_sha(wt_path) == commit2
        assert (wt_path / "app" / "stage2.py").is_file()
        assert sandbox.resolve_base_sha(wt_path, "main") == initial_base

        # Also works when origin/main exists
        main_sha = _git_no_hooks(temp_repo, "rev-parse", "refs/heads/main")
        _git_no_hooks(temp_repo, "update-ref", "refs/remotes/origin/main", main_sha)
        assert sandbox.resolve_base_sha(wt_path, "main") == initial_base

        # Optional ADE no-op hooks
        sandbox.report_worktree_status(
            wt_path, status="in_review", comment="Checking diff", needs_attention=False
        )
        sandbox.attach_worktree_reference(
            wt_path, url="https://example.test/pr/42", kind="pull_request"
        )
        assert sandbox.get_worktree_metadata(wt_path) == {}
    finally:
        sandbox.cleanup_worktree(wt_path)

    # Nonexistent branch fails cleanly without creating a worktree
    with pytest.raises(WorkspaceError):
        sandbox.checkout_existing_branch("FEAT-999", "fc/DOES-NOT-EXIST", "main")
    assert not (sandbox.worktrees_root / "FEAT-999").exists()


def test_run_record_sqlite_migration_and_session_ref_isolation(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_runtime.db"
    # Build a legacy `runs` table without FEAT-004 columns
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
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
        );
        INSERT INTO runs (
            id, spec_id, phase, branch_name, target_branch, started_at, updated_at
        ) VALUES (
            'run-001', 'FEAT-001', 'merged', 'fc/FEAT-001-legacy', 'main',
            '2026-12-20T00:00:00Z', '2026-12-20T00:05:00Z'
        );
        """
    )
    conn.commit()
    conn.close()

    # Opening RuntimeStore twice proves idempotent ALTER TABLE migration
    with RuntimeStore(db_path) as store:
        legacy = store.get_run("run-001")
        assert legacy is not None
        assert legacy.stage == RunStage.FULL
        assert legacy.executor_host is None
        assert legacy.ade_provider is None
        assert legacy.ade_workspace_ref is None
        assert legacy.coding_session_ref is None

        new_run = RunRecord(
            id="run-002",
            spec_id="FEAT-004",
            phase=RunPhase.CODING,
            stage=RunStage.DISPATCH,
            branch_name="fc/FEAT-004-dual-loop",
            target_branch="main",
            executor_host="gpu-box-01",
            ade_provider="orca",
            ade_workspace_ref="orca-wt-42",
            coding_session_ref="sess-abc-123",
        )
        store.create_run(new_run)
        loaded = store.get_run("run-002")
        assert loaded is not None
        assert loaded.stage == RunStage.DISPATCH
        assert loaded.executor_host == "gpu-box-01"
        assert loaded.ade_provider == "orca"
        assert loaded.ade_workspace_ref == "orca-wt-42"
        assert loaded.coding_session_ref == "sess-abc-123"

        updated = store.update_run(
            loaded.model_copy(
                update={"stage": RunStage.CONVERGE, "coding_session_ref": "sess-xyz-999"}
            )
        )
        assert updated.stage == RunStage.CONVERGE
        reloaded = store.get_run("run-002")
        assert reloaded is not None
        assert reloaded.stage == RunStage.CONVERGE
        assert reloaded.coding_session_ref == "sess-xyz-999"

    # Re-opening migrated DB must be idempotent
    with RuntimeStore(db_path) as reopened:
        assert reopened.get_run("run-002") is not None

    # CodingRequest / CodingResult / ReviewResult accept session_ref
    spec = SpecContract(id="FEAT-004", slug="dual-loop", title="Dual loop", kind=SpecKind.FEAT)
    coding_req = CodingRequest(
        run_id="run-002",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="a" * 40,
        session_ref="sess-abc-123",
    )
    coding_res = CodingResult(summary="ok", session_ref="sess-abc-123")
    review_res = ReviewResult(summary="clean", session_ref="rev-sess-1")
    assert coding_req.session_ref == "sess-abc-123"
    assert coding_res.session_ref == "sess-abc-123"
    assert review_res.session_ref == "rev-sess-1"

    # Epistemic Reviewer Isolation: ReviewRequest MUST forbid session_ref and lessons
    assert "session_ref" not in ReviewRequest.model_fields
    assert "lessons" not in ReviewRequest.model_fields
    with pytest.raises(ValidationError):
        ReviewRequest(
            run_id="run-002",
            spec=spec,
            worktree_path=tmp_path,
            base_sha="a" * 40,
            head_sha="b" * 40,
            diff_text="",
            session_ref="forbidden",  # type: ignore[call-arg]
        )
    with pytest.raises(ValidationError):
        ReviewRequest(
            run_id="run-002",
            spec=spec,
            worktree_path=tmp_path,
            base_sha="a" * 40,
            head_sha="b" * 40,
            diff_text="",
            lessons=[],  # type: ignore[call-arg]
        )


def test_worktree_sandbox_cleans_stale_internal_worktree_holding_branch(
    temp_repo: Path,
) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    branch = "fc/FIX-003-stale-branch"

    stale_path, _ = sandbox.prepare_worktree("FIX-OLD", branch, "main")
    assert stale_path.exists()

    # Preparing a new worktree for the same branch cleans up the stale internal one first
    fresh_path, _ = sandbox.prepare_worktree("FIX-003", branch, "main")
    try:
        assert not stale_path.exists()
        assert fresh_path.exists()
        assert fresh_path.name == "FIX-003"
    finally:
        sandbox.cleanup_worktree(fresh_path)


def test_worktree_sandbox_raises_actionable_error_for_external_branch_conflict(
    temp_repo: Path, tmp_path: Path
) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    branch = "fc/FIX-003-external-conflict"
    external_wt = tmp_path / "external-checkout"

    subprocess.run(
        [
            "/usr/bin/git",
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "-b",
            branch,
            str(external_wt),
            "main",
        ],
        cwd=temp_repo,
        check=True,
        capture_output=True,
        text=True,
    )

    try:
        with pytest.raises(WorkspaceError) as exc_info:
            sandbox.prepare_worktree("FIX-003", branch, "main")
        msg = str(exc_info.value)
        assert branch in msg
        assert str(external_wt) in msg

        with pytest.raises(WorkspaceError) as promo_exc:
            sandbox.prepare_promotion_worktree("PROMOTE-001", branch, "main")
        promo_msg = str(promo_exc.value)
        assert branch in promo_msg
        assert str(external_wt) in promo_msg

        # Main repository itself holding the branch must also fail fast with actionable error
        with pytest.raises(WorkspaceError) as main_exc:
            sandbox.prepare_worktree("FIX-MAIN", "main", "main")
        main_msg = str(main_exc.value)
        assert "main" in main_msg
        assert str(temp_repo) in main_msg
    finally:
        subprocess.run(
            [
                "/usr/bin/git",
                "-c",
                "core.hooksPath=/dev/null",
                "worktree",
                "remove",
                "--force",
                str(external_wt),
            ],
            cwd=temp_repo,
            check=False,
            capture_output=True,
            text=True,
        )
