"""Unit tests for out-of-repo SoloStore, ProcessFileLockSet coordination, and crash recovery."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from forgecruise.models import FindingSeverity, ReviewFinding
from forgecruise.scheduler import OrchestratorLockError, ProcessFileLock
from forgecruise.solo_store import (
    ENV_SOLO_STATE_DIR,
    SOLO_DIR_MODE,
    SOLO_FILE_MODE,
    LocalAncestorChecker,
    SoloGateStatus,
    SoloStore,
    SoloStoreError,
    SoloTaskRecord,
    SoloTaskStatus,
    SoloTrustRecord,
    compute_goal_sha256,
    compute_repo_lock_key,
    resolve_solo_state_dir,
)
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run_git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    proc = subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _run_git(repo_dir, "init", "-b", "main")
    _run_git(repo_dir, "config", "user.name", "Test User")
    _run_git(repo_dir, "config", "user.email", "test@example.com")
    (repo_dir / "app.py").write_text("print('hello')\n", encoding="utf-8")
    _run_git(repo_dir, "add", "app.py")
    _run_git(repo_dir, "commit", "-m", "initial commit")
    return _run_git(repo_dir, "rev-parse", "HEAD")


def _make_task(
    task_id: str = "SOLO-001",
    *,
    status: SoloTaskStatus = SoloTaskStatus.RUNNING,
    base_branch: str = "main",
    base_sha: str = "a" * 40,
    head_sha: str | None = "b" * 40,
    worktree_path: str | None = None,
    merged_sha: str | None = None,
    cleanup_pending: bool = False,
    failure_reason: str | None = None,
) -> SoloTaskRecord:
    return SoloTaskRecord(
        task_id=task_id,
        title=f"Solo task {task_id}",
        status=status,
        goal_sha256=compute_goal_sha256(f"goal for {task_id}"),
        base_branch=base_branch,
        base_sha=base_sha,
        branch_name=f"solo/{task_id.lower()}",
        head_sha=head_sha,
        worktree_path=worktree_path,
        coding_runner="codex",
        review_runner="antigravity",
        verify_cmd="pytest -q",
        verify_cmd_source="auto",
        verify_config_fingerprint="fp-1234",
        allowed_paths=["forgecruise/"],
        protected_paths=[".github/**"],
        authorized_protected_paths=[],
        max_autofix_rounds=2,
        budgets={"coding_timeout_sec": 600, "review_timeout_sec": 300},
        merged_sha=merged_sha,
        cleanup_pending=cleanup_pending,
        failure_reason=failure_reason,
    )


class _StubAncestorChecker:
    def __init__(self, pairs: set[tuple[str, str]]) -> None:
        self._pairs = set(pairs)
        self.calls: list[tuple[str, str]] = []

    def is_local_ancestor(self, ancestor_sha: str, base_branch: str) -> bool:
        self.calls.append((ancestor_sha, base_branch))
        return (ancestor_sha, base_branch) in self._pairs


class _RealGitAncestorChecker:
    def __init__(self, repo_root: Path) -> None:
        self._repo_root = repo_root

    def is_local_ancestor(self, ancestor_sha: str, base_branch: str) -> bool:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env["GIT_CONFIG_GLOBAL"] = "/dev/null"
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        proc = subprocess.run(
            [
                "/usr/bin/git",
                "-c",
                "core.hooksPath=/dev/null",
                "merge-base",
                "--is-ancestor",
                ancestor_sha,
                base_branch,
            ],
            cwd=self._repo_root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0


def test_lock_domain_unification_across_main_clone_worktree_subdir_and_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Main clone, linked worktree, subdirs, and symlinks resolve to one sha256 lock domain."""
    main_repo = tmp_path / "main-repo"
    _init_git_repo(main_repo)
    subdir = main_repo / "pkg"
    subdir.mkdir()

    linked_wt = tmp_path / "linked-wt"
    _run_git(main_repo, "worktree", "add", "-b", "feature-wt", str(linked_wt))

    symlink_repo = tmp_path / "repo-symlink"
    symlink_repo.symlink_to(main_repo)

    state_root = tmp_path / "solo-state"
    env = {ENV_SOLO_STATE_DIR: str(state_root)}

    # Even with polluted caller GIT_DIR/GIT_WORK_TREE, identity must stay pinned to target repo.
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "bogus.git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "bogus-wt"))

    expected_common_dir = (main_repo / ".git").resolve()
    expected_key = hashlib.sha256(str(expected_common_dir).encode("utf-8")).hexdigest()[:16]
    assert compute_repo_lock_key(expected_common_dir) == expected_key

    store_main = SoloStore(main_repo, env=env)
    store_subdir = SoloStore(subdir, env=env)
    store_wt = SoloStore(linked_wt, env=env)
    store_symlink = SoloStore(symlink_repo, env=env)

    for candidate in (store_main, store_subdir, store_wt, store_symlink):
        assert candidate.repo_common_dir == expected_common_dir
        assert candidate.git_common_dir == expected_common_dir
        assert candidate.repo_key == expected_key
        assert candidate.state_dir == (state_root / "repos" / expected_key).resolve()
        assert candidate.repo_lock_path == candidate.state_dir / "repo.lock"

    # Tasks saved via main clone are immediately visible from linked worktree and vice versa.
    saved = store_main.save_task(_make_task("SOLO-001"))
    loaded_from_wt = store_wt.get_task("SOLO-001")
    assert loaded_from_wt == saved

    # Zero working-tree pollution in both main clone and linked worktree.
    assert _run_git(main_repo, "status", "--porcelain") == ""
    assert _run_git(linked_wt, "status", "--porcelain") == ""
    assert not (main_repo / ".forgecruise").exists()
    assert not (linked_wt / ".forgecruise").exists()


def test_state_dir_env_precedence_and_fail_closed_in_repo_rejection(tmp_path: Path) -> None:
    """State root respects override > XDG > ~/.local/state and rejects in-repo/git-dir paths."""
    main_repo = tmp_path / "repo"
    _init_git_repo(main_repo)
    linked_wt = tmp_path / "wt-branch"
    _run_git(main_repo, "worktree", "add", "-b", "wt-branch", str(linked_wt))

    common_dir = (main_repo / ".git").resolve()
    key = compute_repo_lock_key(common_dir)

    # 1. Explicit FORGECRUISE_SOLO_STATE_DIR takes precedence over XDG_STATE_HOME and HOME.
    custom_root = tmp_path / "custom-solo"
    xdg_root = tmp_path / "xdg-state"
    fake_home = tmp_path / "fake-home"
    resolved_override = resolve_solo_state_dir(
        main_repo,
        env={
            ENV_SOLO_STATE_DIR: str(custom_root),
            "XDG_STATE_HOME": str(xdg_root),
            "HOME": str(fake_home),
        },
    )
    assert resolved_override.state_dir == (custom_root / "repos" / key).resolve()

    # 2. XDG_STATE_HOME fallback when override is unset or blank.
    resolved_xdg = resolve_solo_state_dir(
        main_repo,
        env={
            ENV_SOLO_STATE_DIR: "   ",
            "XDG_STATE_HOME": str(xdg_root),
            "HOME": str(fake_home),
        },
    )
    assert resolved_xdg.state_dir == (xdg_root / "forgecruise" / "repos" / key).resolve()

    # 3. Default ~/.local/state fallback when both override and XDG_STATE_HOME are unset.
    resolved_default = resolve_solo_state_dir(main_repo, env={"HOME": str(fake_home)})
    assert (
        resolved_default.state_dir
        == (fake_home / ".local" / "state" / "forgecruise" / "repos" / key).resolve()
    )

    # 4. Reject FORGECRUISE_SOLO_STATE_DIR inside repo_root, git_common_dir, or via symlink.
    symlink_to_repo = tmp_path / "escape-repo-link"
    symlink_to_repo.symlink_to(main_repo)
    symlink_to_git = tmp_path / "escape-git-link"
    symlink_to_git.symlink_to(common_dir)

    forbidden_paths = [
        main_repo,
        main_repo / ".solo-state",
        common_dir,
        common_dir / "solo-state",
        symlink_to_repo / "nested-state",
        symlink_to_git / "nested-state",
    ]
    for bad_path in forbidden_paths:
        with pytest.raises((SoloStoreError, ValueError)):
            SoloStore(main_repo, env={ENV_SOLO_STATE_DIR: str(bad_path)})

    # Linked worktree rejects its own worktree root, main repo root, and git_common_dir.
    for bad_wt_path in (linked_wt / "state", main_repo / "state", common_dir / "state"):
        with pytest.raises(SoloStoreError):
            SoloStore(linked_wt, env={ENV_SOLO_STATE_DIR: str(bad_wt_path)})

    # Separate --separate-git-dir repo also rejects paths inside external git_common_dir.
    sep_work = tmp_path / "sep-work"
    sep_git = tmp_path / "sep-external.git"
    sep_work.mkdir()
    _run_git(sep_work, "init", f"--separate-git-dir={sep_git}", "-b", "main")
    with pytest.raises(SoloStoreError):
        SoloStore(sep_work, env={ENV_SOLO_STATE_DIR: str(sep_git / "solo")})
    with pytest.raises(SoloStoreError):
        SoloStore(sep_work, env={ENV_SOLO_STATE_DIR: str(sep_work / "solo")})


def test_private_permissions_atomic_write_fsync_and_error_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """State dirs use 0o700, JSON files use 0o600, writes fsync+replace and clean up on error."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    state_root = tmp_path / "state"
    store = SoloStore(repo, env={ENV_SOLO_STATE_DIR: str(state_root)})

    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def _spy_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _spy_fsync)

    old_umask = os.umask(0o000)
    try:
        task_v1 = store.save_task(_make_task("SOLO-001", status=SoloTaskStatus.READY))
        trust = store.save_trust(
            SoloTrustRecord(
                repo_common_dir=str(store.repo_common_dir),
                verify_cmd_source="auto",
                verify_cmd="pytest -q",
                verify_config_fingerprint="fp-abc",
                coding_runner="codex",
                review_runner="antigravity",
            )
        )
        cache_dir = store.task_cache_dir("SOLO-001", create=True)
    finally:
        os.umask(old_umask)

    assert len(fsync_calls) >= 2
    for directory in (
        store.state_dir,
        store.tasks_dir,
        store.locks_dir,
        store.worktrees_dir,
        store.caches_dir,
        cache_dir,
    ):
        assert directory.is_dir()
        assert (directory.stat().st_mode & 0o777) == SOLO_DIR_MODE

    task_file = store.task_path("SOLO-001")
    assert (task_file.stat().st_mode & 0o777) == SOLO_FILE_MODE
    assert (store.trust_path.stat().st_mode & 0o777) == SOLO_FILE_MODE
    assert store.load_trust() == trust
    assert list(store.tasks_dir.glob("*.tmp")) == []

    # Simulate os.replace failure: original file stays intact and temp file is cleaned up.
    def _fail_replace(_src: Path | str, _dst: Path | str) -> None:
        raise OSError("simulated rename failure")

    monkeypatch.setattr(os, "replace", _fail_replace)
    with pytest.raises(OSError, match="simulated rename failure"):
        store.save_task(task_v1.model_copy(update={"status": SoloTaskStatus.DROPPED}))

    assert list(store.tasks_dir.glob(".*")) == []
    assert store.get_task("SOLO-001") == task_v1

    # Symlinked task file is rejected fail-closed on read and write.
    monkeypatch.undo()
    decoy = tmp_path / "decoy.json"
    decoy.write_text("{}", encoding="utf-8")
    symlink_task = store.task_path("SOLO-002")
    symlink_task.symlink_to(decoy)
    with pytest.raises(SoloStoreError):
        store.get_task("SOLO-002")
    with pytest.raises(SoloStoreError):
        store.save_task(_make_task("SOLO-002"))


def test_strict_schema_version_1_validation_crud_and_trust_matching(tmp_path: Path) -> None:
    """Models enforce schema_version=1 + extra='forbid', CRUD ordering, and trust matching."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    store = SoloStore(repo, env={ENV_SOLO_STATE_DIR: str(tmp_path / "state")})

    # Reject bad schema_version and extra/stdout fields on both models.
    base_task_dict = _make_task("SOLO-001").model_dump()
    for bad_version in (0, 2, "1", True, None):
        with pytest.raises(ValidationError):
            SoloTaskRecord.model_validate({**base_task_dict, "schema_version": bad_version})

    with pytest.raises(ValidationError):
        SoloTaskRecord.model_validate({**base_task_dict, "raw_stdout": "leaked blob"})

    base_trust_dict = SoloTrustRecord(
        repo_common_dir=str(store.repo_common_dir),
        verify_cmd_source="auto",
        verify_cmd="pytest -q",
        verify_config_fingerprint="fp-1",
        coding_runner="codex",
        review_runner="antigravity",
    ).model_dump()
    with pytest.raises(ValidationError):
        SoloTrustRecord.model_validate({**base_trust_dict, "schema_version": 2})
    with pytest.raises(ValidationError):
        SoloTrustRecord.model_validate({**base_trust_dict, "extra_key": "nope"})

    # Reject path-traversal task IDs.
    with pytest.raises(SoloStoreError):
        store.task_cache_dir("../SOLO-001")
    with pytest.raises(SoloStoreError):
        store.task_worktree_dir("SOLO-001/../../etc")

    # next_task_id, CRUD, numeric sorting, and include_terminal filtering.
    assert store.next_task_id() == "SOLO-001"
    finding = ReviewFinding(
        id="F-001",
        run_id="SOLO-001",
        round_num=1,
        severity=FindingSeverity.MINOR,
        title="Minor naming nit",
    )
    t1 = _make_task("SOLO-001", status=SoloTaskStatus.MERGED).model_copy(
        update={
            "path_guard_status": SoloGateStatus.PASSED,
            "existing_test_guard_status": SoloGateStatus.PASSED,
            "review_status": SoloGateStatus.PASSED,
            "verify_status": SoloGateStatus.PASSED,
            "remaining_findings": [finding],
        }
    )
    t2 = _make_task("SOLO-002", status=SoloTaskStatus.READY)
    t10 = _make_task("SOLO-010", status=SoloTaskStatus.DROPPED)
    store.save_task(t10)
    store.save_task(t1)
    store.save_task(t2)

    assert store.next_task_id() == "SOLO-011"
    assert [t.task_id for t in store.list_tasks(include_terminal=True)] == [
        "SOLO-001",
        "SOLO-002",
        "SOLO-010",
    ]
    assert [t.task_id for t in store.list_tasks(include_terminal=False)] == ["SOLO-002"]
    assert store.task_worktree_dir("SOLO-002") == store.worktrees_dir / "SOLO-002"
    assert not store.task_worktree_dir("SOLO-002").exists()

    # Corrupt JSON / wrong schema_version / task_id mismatch on disk fail closed.
    bad_file = store.task_path("SOLO-099")
    bad_file.write_text(json.dumps({**base_task_dict, "task_id": "SOLO-099", "schema_version": 2}))
    with pytest.raises(SoloStoreError):
        store.get_task("SOLO-099")
    bad_file.write_text(json.dumps({**base_task_dict, "task_id": "SOLO-001"}))
    with pytest.raises(SoloStoreError, match="mismatch"):
        store.get_task("SOLO-099")
    bad_file.unlink()

    # Trust record round-trip, repo mismatch rejection, and matches_trust checks.
    assert store.load_trust() is None
    assert (
        store.matches_trust(
            verify_cmd_source="auto",
            verify_cmd="pytest -q",
            verify_config_fingerprint="fp-1",
            coding_runner="codex",
            review_runner="antigravity",
        )
        is False
    )

    trust = SoloTrustRecord(
        repo_common_dir=str(store.repo_common_dir),
        verify_cmd_source="auto",
        verify_cmd="pytest -q",
        verify_config_fingerprint="fp-1",
        coding_runner="codex",
        review_runner="antigravity",
    )
    store.save_trust(trust)
    assert store.matches_trust(trust) is True
    assert (
        store.matches_trust(
            verify_cmd_source="auto",
            verify_cmd="pytest -q",
            verify_config_fingerprint="fp-1",
            coding_runner="codex",
            review_runner="antigravity",
        )
        is True
    )
    assert (
        store.matches_trust(
            verify_cmd_source="auto",
            verify_cmd="pytest -q",
            verify_config_fingerprint="fp-CHANGED",
            coding_runner="codex",
            review_runner="antigravity",
        )
        is False
    )
    assert (
        store.matches_trust(
            verify_cmd_source="auto",
            verify_cmd="pytest -q",
            verify_config_fingerprint="fp-1",
            coding_runner="antigravity",
            review_runner="antigravity",
        )
        is False
    )

    other_repo = tmp_path / "other-repo"
    _init_git_repo(other_repo)
    with pytest.raises(SoloStoreError):
        store.save_trust(
            trust.model_copy(update={"repo_common_dir": str((other_repo / ".git").resolve())})
        )


def test_solo_store_reuses_process_file_lock_with_zero_bespoke_fcntl() -> None:
    """`forgecruise/solo_store.py` must reuse `ProcessFileLock` with zero direct `fcntl` import."""
    source = (REPO_ROOT / "forgecruise" / "solo_store.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module.split(".")[0])
    assert "fcntl" not in imported_modules


def test_repo_lock_coordinates_sorted_with_l1_orchestrator_lock(tmp_path: Path) -> None:
    """`repo_lock()` coordinates repo.lock and L1 orchestrator.lock in sorted path order."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    linked_wt = tmp_path / "wt-l1"
    _run_git(repo, "worktree", "add", "-b", "wt-l1", str(linked_wt))

    state_root = tmp_path / "solo-state"
    store = SoloStore(repo, env={ENV_SOLO_STATE_DIR: str(state_root)})
    store_wt = SoloStore(linked_wt, env={ENV_SOLO_STATE_DIR: str(state_root)})

    # Without .forgecruise/state, only repo.lock is acquired and repo stays clean.
    assert store.repo_lock_paths() == [store.repo_lock_path.resolve()]
    with store.repo_lock() as lock_set:
        assert lock_set.locked is True
    assert not (repo / ".forgecruise").exists()

    # Once single-repo L1 .forgecruise/state exists, both locks coordinate in sorted path order.
    l1_state = repo / ".forgecruise" / "state"
    l1_state.mkdir(parents=True)
    l1_lock = (l1_state / "orchestrator.lock").resolve()

    expected_sorted = sorted([store.repo_lock_path.resolve(), l1_lock], key=str)
    assert store.repo_lock_paths() == expected_sorted
    assert store_wt.repo_lock_paths() == expected_sorted

    # Held L1 orchestrator.lock blocks solo repo_lock() cleanly and releases any earlier lock.
    with ProcessFileLock(l1_lock, mode="daemon", scope="l1"):
        with pytest.raises(OrchestratorLockError):
            store.repo_lock().acquire()

        skipped_set = store.repo_lock(skip_if_locked=True).acquire()
        assert skipped_set.skipped is True
        assert skipped_set.locked is False

        # repo.lock MUST NOT be leaked when orchestrator.lock contended.
        with ProcessFileLock(store.repo_lock_path, mode="probe") as probe_repo:
            assert probe_repo.locked is True

    # Conversely, held solo repo_lock() blocks an L1 orchestrator.lock acquisition.
    with store.repo_lock() as held_solo:
        assert held_solo.locked is True
        with pytest.raises(OrchestratorLockError):
            ProcessFileLock(l1_lock, mode="daemon").acquire()
        with pytest.raises(OrchestratorLockError):
            store_wt.repo_lock().acquire()


def test_repo_lock_rejects_symlinked_l1_entries_and_lock_files(tmp_path: Path) -> None:
    """Symlinked `.forgecruise`, `state`, or `orchestrator.lock` fail closed without clobbering."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    linked_wt = tmp_path / "wt-symlink-check"
    _run_git(repo, "worktree", "add", "-b", "wt-symlink-check", str(linked_wt))

    state_root = tmp_path / "solo-state"
    store = SoloStore(repo, env={ENV_SOLO_STATE_DIR: str(state_root)})
    store_wt = SoloStore(linked_wt, env={ENV_SOLO_STATE_DIR: str(state_root)})

    # 1. Symlinked `<repo_root>/.forgecruise` pointing outside the repo.
    external_fc = tmp_path / "external-fc"
    (external_fc / "state").mkdir(parents=True)
    victim_1 = external_fc / "state" / "orchestrator.lock"
    victim_1.write_text("DO_NOT_CLOBBER_1\n", encoding="utf-8")

    fc_link = repo / ".forgecruise"
    fc_link.symlink_to(external_fc)
    for candidate_store in (store, store_wt):
        with pytest.raises(SoloStoreError, match="symlinked L1 directory"):
            candidate_store.repo_lock_paths()
        with pytest.raises(SoloStoreError, match="symlinked L1 directory"):
            candidate_store.repo_lock()
    assert victim_1.read_text(encoding="utf-8") == "DO_NOT_CLOBBER_1\n"
    fc_link.unlink()

    # 2. Symlinked `<repo_root>/.forgecruise/state` pointing outside the repo.
    external_state = tmp_path / "external-state"
    external_state.mkdir()
    victim_2 = external_state / "orchestrator.lock"
    victim_2.write_text("DO_NOT_CLOBBER_2\n", encoding="utf-8")

    (repo / ".forgecruise").mkdir()
    state_link = repo / ".forgecruise" / "state"
    state_link.symlink_to(external_state)
    for candidate_store in (store, store_wt):
        with pytest.raises(SoloStoreError, match="symlinked L1 state directory"):
            candidate_store.repo_lock_paths()
        with pytest.raises(SoloStoreError, match="symlinked L1 state directory"):
            candidate_store.repo_lock()
    assert victim_2.read_text(encoding="utf-8") == "DO_NOT_CLOBBER_2\n"
    state_link.unlink()

    # 3. Symlinked `<repo_root>/.forgecruise/state/orchestrator.lock` -> external file.
    l1_state = repo / ".forgecruise" / "state"
    l1_state.mkdir()
    victim_3 = tmp_path / "victim-file.txt"
    victim_3.write_text("DO_NOT_CLOBBER_3\n", encoding="utf-8")
    lock_link = l1_state / "orchestrator.lock"
    lock_link.symlink_to(victim_3)
    for candidate_store in (store, store_wt):
        with pytest.raises(SoloStoreError, match="symlinked L1 orchestrator lock"):
            candidate_store.repo_lock_paths()
        with pytest.raises(SoloStoreError, match="symlinked L1 orchestrator lock"):
            candidate_store.repo_lock()
    assert victim_3.read_text(encoding="utf-8") == "DO_NOT_CLOBBER_3\n"
    lock_link.unlink()

    # 4. Dangling symlink at `orchestrator.lock` must NOT create external target file.
    nonexistent_target = tmp_path / "must-not-be-created.txt"
    lock_link.symlink_to(nonexistent_target)
    with pytest.raises(SoloStoreError, match="symlinked L1 orchestrator lock"):
        store.repo_lock()
    assert not nonexistent_target.exists()
    lock_link.unlink()

    # 5. Symlinked `orchestrator.lock` pointing to another in-repo file must fail closed.
    lock_link.symlink_to(repo / "app.py")
    with pytest.raises(SoloStoreError, match="symlinked L1 orchestrator lock"):
        store.repo_lock()
    assert (repo / "app.py").read_text(encoding="utf-8") == "print('hello')\n"
    lock_link.unlink()

    # 6. Non-regular entry (directory) at `orchestrator.lock` must fail closed.
    lock_link.mkdir()
    with pytest.raises(SoloStoreError, match="non-regular L1 orchestrator lock"):
        store.repo_lock()
    lock_link.rmdir()

    # 7. Symlinked out-of-repo `repo.lock` and per-task lock fail closed as well.
    store.ensure_layout()
    victim_4 = tmp_path / "victim-repo-lock.txt"
    victim_4.write_text("DO_NOT_CLOBBER_4\n", encoding="utf-8")
    store.repo_lock_path.symlink_to(victim_4)
    with pytest.raises(SoloStoreError, match="symlinked repo lock"):
        store.repo_lock()
    assert victim_4.read_text(encoding="utf-8") == "DO_NOT_CLOBBER_4\n"
    store.repo_lock_path.unlink()

    task_lock_file = store.task_lock_path("SOLO-001")
    task_lock_file.symlink_to(victim_4)
    with pytest.raises(SoloStoreError, match="symlinked task lock"):
        store.task_lock("SOLO-001")
    with pytest.raises(SoloStoreError, match="symlinked task lock"):
        store.is_task_lock_held("SOLO-001")
    assert victim_4.read_text(encoding="utf-8") == "DO_NOT_CLOBBER_4\n"
    task_lock_file.unlink()


def _spawn_task_lock_holder(
    repo_path: Path, state_root: Path, task_id: str
) -> subprocess.Popen[str]:
    script = (
        "import sys, time; "
        "from pathlib import Path; "
        "from forgecruise.solo_store import ENV_SOLO_STATE_DIR, SoloStore; "
        "store = SoloStore(Path(sys.argv[1]), env={ENV_SOLO_STATE_DIR: sys.argv[2]}); "
        "lock = store.task_lock(sys.argv[3]).acquire(); "
        "print('LOCKED', flush=True); "
        "time.sleep(60)"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(repo_path), str(state_root), task_id],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    ready_line = proc.stdout.readline().strip()
    if ready_line != "LOCKED":
        stderr = proc.stderr.read() if proc.stderr else ""
        proc.kill()
        proc.wait(timeout=5)
        raise AssertionError(f"Lock holder failed to start: stdout={ready_line!r} stderr={stderr}")
    return proc


def test_cross_process_per_task_flock_liveness_and_sigkill_release(tmp_path: Path) -> None:
    """Real subprocess per-task OS flock is detected while alive and auto-released on SIGKILL."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    state_root = tmp_path / "state"
    store = SoloStore(repo, env={ENV_SOLO_STATE_DIR: str(state_root)})

    assert store.is_task_lock_held("SOLO-001") is False

    holder = _spawn_task_lock_holder(repo, state_root, "SOLO-001")
    try:
        assert store.is_task_lock_held("SOLO-001") is True
        probe_lock = store.task_lock("SOLO-001", skip_if_locked=True).acquire()
        assert probe_lock.skipped is True
        assert probe_lock.locked is False

        # Hard-kill child process (simulating crash); kernel releases flock immediately.
        holder.send_signal(signal.SIGKILL)
        holder.wait(timeout=5)
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=5)

    assert store.is_task_lock_held("SOLO-001") is False
    with store.task_lock("SOLO-001") as reacquired:
        assert reacquired.locked is True
        assert store.is_task_lock_held("SOLO-001") is True
    assert store.is_task_lock_held("SOLO-001") is False


def test_reconcile_tasks_handles_live_dead_running_and_merging_git_truth(tmp_path: Path) -> None:
    """Crash reconciliation respects live flocks and reconciles RUNNING/MERGING/cleanup_pending."""
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)
    state_root = tmp_path / "state"
    store = SoloStore(repo, env={ENV_SOLO_STATE_DIR: str(state_root)})

    # Create preserved worktree placeholder dirs to prove reconcile never deletes worktrees.
    wt_dead_running = store.task_worktree_dir("SOLO-002")
    wt_dead_running.mkdir(parents=True)
    wt_merging_unmerged = store.task_worktree_dir("SOLO-004")
    wt_merging_unmerged.mkdir(parents=True)
    wt_cleanup_unmerged = store.task_worktree_dir("SOLO-008")
    wt_cleanup_unmerged.mkdir(parents=True)

    live_running = store.save_task(_make_task("SOLO-001", status=SoloTaskStatus.RUNNING))
    store.save_task(
        _make_task(
            "SOLO-002",
            status=SoloTaskStatus.RUNNING,
            base_sha=base_sha,
            worktree_path=str(wt_dead_running),
        )
    )
    store.save_task(
        _make_task(
            "SOLO-003",
            status=SoloTaskStatus.MERGING,
            base_sha=base_sha,
            head_sha="1" * 40,
        )
    )
    store.save_task(
        _make_task(
            "SOLO-004",
            status=SoloTaskStatus.MERGING,
            base_sha=base_sha,
            head_sha="2" * 40,
            worktree_path=str(wt_merging_unmerged),
        )
    )
    store.save_task(
        _make_task(
            "SOLO-005",
            status=SoloTaskStatus.MERGED,
            base_sha=base_sha,
            head_sha="3" * 40,
            merged_sha=None,
            cleanup_pending=True,
        )
    )
    store.save_task(
        _make_task(
            "SOLO-006",
            status=SoloTaskStatus.MERGING,
            base_sha=base_sha,
            head_sha=None,
        )
    )
    store.save_task(
        _make_task(
            "SOLO-007",
            status=SoloTaskStatus.MERGED,
            base_sha=base_sha,
            head_sha="4" * 40,
            merged_sha="5" * 40,
            cleanup_pending=True,
        )
    )
    store.save_task(
        _make_task(
            "SOLO-008",
            status=SoloTaskStatus.MERGED,
            base_sha=base_sha,
            head_sha="6" * 40,
            merged_sha=None,
            cleanup_pending=True,
            worktree_path=str(wt_cleanup_unmerged),
        )
    )
    ready_untouched = store.save_task(_make_task("SOLO-009", status=SoloTaskStatus.READY))

    checker = _StubAncestorChecker(
        {
            ("1" * 40, "main"),
            ("3" * 40, "main"),
            ("5" * 40, "main"),
        }
    )
    assert isinstance(checker, LocalAncestorChecker)

    # Hold real cross-process lock for SOLO-001 so it stays RUNNING.
    holder = _spawn_task_lock_holder(repo, state_root, "SOLO-001")
    try:
        reconciled = store.reconcile_tasks(checker)
    finally:
        holder.send_signal(signal.SIGKILL)
        holder.wait(timeout=5)

    reconciled_by_id = {rec.task_id: rec for rec in reconciled}
    assert set(reconciled_by_id.keys()) == {
        "SOLO-002",
        "SOLO-003",
        "SOLO-004",
        "SOLO-005",
        "SOLO-006",
        "SOLO-008",
    }

    # SOLO-001 was live -> untouched.
    assert store.get_task("SOLO-001") == live_running

    # SOLO-002 dead RUNNING -> NEEDS_ATTENTION with exact failure_reason & preserved worktree.
    rec_002 = store.get_task("SOLO-002")
    assert rec_002 is not None
    assert rec_002.status == SoloTaskStatus.NEEDS_ATTENTION
    assert rec_002.failure_reason == "Interrupted before completion"
    assert rec_002.worktree_path == str(wt_dead_running)
    assert wt_dead_running.is_dir()

    # SOLO-003 MERGING already in base_branch -> solidified MERGED + merged_sha + cleanup_pending.
    rec_003 = store.get_task("SOLO-003")
    assert rec_003 is not None
    assert rec_003.status == SoloTaskStatus.MERGED
    assert rec_003.merged_sha == "1" * 40
    assert rec_003.cleanup_pending is True
    assert rec_003.failure_reason is None

    # SOLO-004 MERGING not in base_branch -> NEEDS_ATTENTION with diagnostic & preserved worktree.
    rec_004 = store.get_task("SOLO-004")
    assert rec_004 is not None
    assert rec_004.status == SoloTaskStatus.NEEDS_ATTENTION
    assert rec_004.merged_sha is None
    assert rec_004.cleanup_pending is False
    assert rec_004.failure_reason is not None and "main" in rec_004.failure_reason
    assert wt_merging_unmerged.is_dir()

    # SOLO-005 MERGED cleanup_pending with missing merged_sha -> solidified merged_sha=head_sha.
    rec_005 = store.get_task("SOLO-005")
    assert rec_005 is not None
    assert rec_005.status == SoloTaskStatus.MERGED
    assert rec_005.merged_sha == "3" * 40
    assert rec_005.cleanup_pending is True

    # SOLO-006 MERGING without head_sha -> NEEDS_ATTENTION with diagnostic.
    rec_006 = store.get_task("SOLO-006")
    assert rec_006 is not None
    assert rec_006.status == SoloTaskStatus.NEEDS_ATTENTION
    assert rec_006.failure_reason is not None and "head_sha" in rec_006.failure_reason

    # SOLO-007 MERGED cleanup_pending via squash merged_sha -> preserved ready for cleanup.
    rec_007 = store.get_task("SOLO-007")
    assert rec_007 is not None
    assert rec_007.status == SoloTaskStatus.MERGED
    assert rec_007.merged_sha == "5" * 40
    assert rec_007.cleanup_pending is True

    # SOLO-008 MERGED cleanup_pending with neither head_sha nor merged_sha on main -> safe halt.
    rec_008 = store.get_task("SOLO-008")
    assert rec_008 is not None
    assert rec_008.status == SoloTaskStatus.NEEDS_ATTENTION
    assert rec_008.cleanup_pending is False
    assert wt_cleanup_unmerged.is_dir()

    # SOLO-009 READY -> untouched.
    assert store.get_task("SOLO-009") == ready_untouched

    # After SOLO-001 holder died, second reconcile transitions SOLO-001 and is idempotent on rest.
    reconciled_second = store.reconcile_tasks(checker)
    assert [r.task_id for r in reconciled_second] == ["SOLO-001"]
    rec_001 = store.get_task("SOLO-001")
    assert rec_001 is not None
    assert rec_001.status == SoloTaskStatus.NEEDS_ATTENTION
    assert rec_001.failure_reason == "Interrupted before completion"


def test_reconcile_tasks_with_real_git_ancestry(tmp_path: Path) -> None:
    """Verify Git-truth reconciliation end-to-end against real `git merge-base --is-ancestor`."""
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)
    store = SoloStore(repo, env={ENV_SOLO_STATE_DIR: str(tmp_path / "state")})

    # Create a merged branch commit on main and an unmerged branch commit off base_sha.
    _run_git(repo, "checkout", "-b", "solo/solo-001")
    (repo / "merged.txt").write_text("merged\n", encoding="utf-8")
    _run_git(repo, "add", "merged.txt")
    _run_git(repo, "commit", "-m", "solo-001 work")
    merged_head = _run_git(repo, "rev-parse", "HEAD")

    _run_git(repo, "checkout", "main")
    _run_git(repo, "merge", "--ff-only", "solo/solo-001")

    _run_git(repo, "checkout", "-b", "solo/solo-002", base_sha)
    (repo / "unmerged.txt").write_text("unmerged\n", encoding="utf-8")
    _run_git(repo, "add", "unmerged.txt")
    _run_git(repo, "commit", "-m", "solo-002 work")
    unmerged_head = _run_git(repo, "rev-parse", "HEAD")
    _run_git(repo, "checkout", "main")

    store.save_task(
        _make_task(
            "SOLO-001",
            status=SoloTaskStatus.MERGING,
            base_sha=base_sha,
            head_sha=merged_head,
        )
    )
    store.save_task(
        _make_task(
            "SOLO-002",
            status=SoloTaskStatus.MERGING,
            base_sha=base_sha,
            head_sha=unmerged_head,
        )
    )

    reconciled = store.reconcile_tasks(_RealGitAncestorChecker(repo))
    assert [r.task_id for r in reconciled] == ["SOLO-001", "SOLO-002"]

    rec_1 = store.get_task("SOLO-001")
    rec_2 = store.get_task("SOLO-002")
    assert rec_1 is not None and rec_1.status == SoloTaskStatus.MERGED
    assert rec_1.merged_sha == merged_head and rec_1.cleanup_pending is True
    assert rec_2 is not None and rec_2.status == SoloTaskStatus.NEEDS_ATTENTION
    assert rec_2.merged_sha is None and rec_2.cleanup_pending is False


def test_solo_task_record_persists_optional_total_timeout_and_idle_budgets(
    tmp_path: Path,
) -> None:
    """`SoloStore` round-trips `total_timeout_sec=None`, relaxed ceilings, and `0` idle flags."""
    repo = tmp_path / "repo-budgets"
    base_sha = _init_git_repo(repo)
    store = SoloStore(repo, env={ENV_SOLO_STATE_DIR: str(tmp_path / "state")})

    budgets = {
        "coding_timeout_sec": 14400.0,
        "review_timeout_sec": 7200.0,
        "verify_timeout_sec": 7200.0,
        "agent_idle_timeout_sec": 1200,
        "verify_idle_timeout_sec": 0,
        "total_timeout_sec": None,
    }
    saved = store.save_task(
        _make_task("SOLO-010", status=SoloTaskStatus.READY, base_sha=base_sha).model_copy(
            update={"budgets": budgets}
        )
    )
    reloaded = store.get_task("SOLO-010")
    assert reloaded is not None
    assert saved.budgets == budgets
    assert reloaded.budgets == budgets
    assert reloaded.budgets["total_timeout_sec"] is None
    assert reloaded.budgets["verify_idle_timeout_sec"] == 0
