"""Unit tests for L0 Solo frozen-commit quality loop (`SoloTaskRunner`) and `SoloLander`."""

from __future__ import annotations

import ast
import os
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from forgecruise.detect import DetectedSoloEnvironment, RunnerCapabilities
from forgecruise.models import (
    CodeAnchor,
    CodingRequest,
    CodingResult,
    CommandExecutionResult,
    FindingSeverity,
    LedgerResolutionVerdict,
    Lesson,
    ReviewCompletionStatus,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
)
from forgecruise.runners._protocol import RunnerExecutionError
from forgecruise.runners.mock import MockRunner, MockScenario
from forgecruise.solo import (
    SOLO_DEFAULT_PROTECTED_PATHS,
    SoloBudgets,
    SoloLander,
    SoloLandingError,
    SoloProgressEvent,
    SoloRunRequest,
    SoloSandboxProtocol,
    SoloTaskRunner,
    SoloTrustError,
    _build_default_solo_sandbox,
    _safe_remove_cache_tree,
    build_solo_trust_record,
    compute_verify_config_fingerprint,
    evaluate_existing_test_and_control_guard,
)
from forgecruise.solo_store import (
    ENV_SOLO_STATE_DIR,
    SoloGateStatus,
    SoloStore,
    SoloTaskStatus,
)
from forgecruise.workspace import WorkspaceError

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


def _init_repo(tmp_path: Path, *, extra_files: dict[str, str] | None = None) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(repo, "init", "-b", "main")
    _run_git(repo, "config", "user.name", "Test Engineer")
    _run_git(repo, "config", "user.email", "engineer@example.com")

    base_files: dict[str, str] = {
        "app.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
        "tests/test_existing.py": (
            "from app import add\n\ndef test_add() -> None:\n    assert add(1, 2) == 3\n"
        ),
        "package.json": '{"name": "demo", "scripts": {"test": "echo ok"}}\n',
    }
    if extra_files:
        base_files.update(extra_files)

    for rel, content in base_files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-m", "initial commit")
    return repo, _run_git(repo, "rev-parse", "HEAD")


def _make_store(tmp_path: Path, repo: Path) -> SoloStore:
    state_root = tmp_path / "solo-state"
    return SoloStore(repo, env={ENV_SOLO_STATE_DIR: str(state_root)})


class _ScriptedRealRunner:
    """Non-mock AgentRunner stub simulating a real runner for deterministic unit tests."""

    runner_kind = "codex"
    requires_explicit_consent = False

    def __init__(
        self,
        *,
        on_coding: Callable[[CodingRequest, list[Lesson], threading.Event | None], CodingResult]
        | None = None,
        on_review: Callable[[ReviewRequest, threading.Event | None], ReviewResult] | None = None,
    ) -> None:
        self._on_coding = on_coding
        self._on_review = on_review
        self.coding_calls: list[tuple[CodingRequest, list[Lesson]]] = []
        self.review_calls: list[ReviewRequest] = []
        self.received_stop_events: list[threading.Event | None] = []

    def run_coding(
        self,
        request: CodingRequest,
        lessons: list[Lesson],
        *,
        stop_event: threading.Event | None = None,
    ) -> CodingResult:
        self.coding_calls.append((request, list(lessons)))
        self.received_stop_events.append(stop_event)
        if self._on_coding is not None:
            return self._on_coding(request, lessons, stop_event)
        target = request.worktree_path / "app.py"
        target.write_text(
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n\n"
            "def mul(a: int, b: int) -> int:\n"
            "    return a * b\n",
            encoding="utf-8",
        )
        return CodingResult(summary="Implemented mul()", duration_ms=10)

    def run_review(
        self,
        request: ReviewRequest,
        *,
        stop_event: threading.Event | None = None,
    ) -> ReviewResult:
        self.review_calls.append(request)
        self.received_stop_events.append(stop_event)
        if self._on_review is not None:
            return self._on_review(request, stop_event)
        if request.review_mode == ReviewMode.LEDGER_AUDIT:
            resolutions = [
                LedgerResolutionVerdict(
                    finding_id=item.id,
                    status="resolved",
                    rationale="Verified fixed in pinned head.",
                    anchors=[
                        CodeAnchor(
                            side="head",
                            file_path="app.py",
                            start_line=1,
                            end_line=1,
                            quote=(request.worktree_path / "app.py")
                            .read_text(encoding="utf-8")
                            .splitlines()[0],
                        )
                    ],
                )
                for item in request.prior_findings
            ]
            return ReviewResult(
                summary="Ledger resolved.",
                findings=[],
                ledger_resolutions=resolutions,
                duration_ms=5,
            )
        return ReviewResult(summary="Clean review.", findings=[], duration_ms=5)


class _SpySoloSandbox:
    """Delegates every FEAT-052 sandbox method while recording exact call order and arguments."""

    def __init__(self, inner: SoloSandboxProtocol) -> None:
        self._inner = inner
        self.events: list[str] = []
        self.verify_cache_dirs: list[Path | None] = []
        self.verify_stop_events: list[threading.Event | None] = []
        self.fail_cleanup_once: bool = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def resolve_local_branch_sha(self, branch: str) -> str:
        return self._inner.resolve_local_branch_sha(branch)

    def create_new_worktree(self, task_id: str, branch_name: str, base_sha: str) -> Path:
        self.events.append("create_new_worktree")
        return self._inner.create_new_worktree(task_id, branch_name, base_sha)

    def is_local_ancestor(self, ancestor_sha: str, base_branch: str) -> bool:
        return self._inner.is_local_ancestor(ancestor_sha, base_branch)

    def commit_all(self, worktree_path: Path, message: str) -> str:
        self.events.append("commit_all")
        return self._inner.commit_all(worktree_path, message)

    def check_path_boundaries(self, worktree_path: Path, base_sha: str, spec: Any) -> Any:
        self.events.append("check_path_boundaries")
        return self._inner.check_path_boundaries(worktree_path, base_sha, spec)

    def get_diff_name_status(
        self, worktree_path: Path, base_sha: str, head_sha: str
    ) -> list[tuple[str, str]]:
        self.events.append("get_diff_name_status")
        return self._inner.get_diff_name_status(worktree_path, base_sha, head_sha)

    def get_patch_between(
        self, worktree_path: Path, base_sha: str, head_sha: str, *, stat: bool = False
    ) -> str:
        self.events.append("get_patch_between")
        return self._inner.get_patch_between(worktree_path, base_sha, head_sha, stat=stat)

    def clean_untracked_worktree_artifacts(self, worktree_path: Path) -> None:
        self.events.append("clean_untracked_worktree_artifacts")
        self._inner.clean_untracked_worktree_artifacts(worktree_path)

    def check_local_ff_landing_preconditions(
        self,
        *,
        base_branch: str,
        expected_base_sha: str,
        branch_name: str,
        expected_head_sha: str,
    ) -> tuple[bool, str]:
        self.events.append("check_local_ff_landing_preconditions")
        return self._inner.check_local_ff_landing_preconditions(
            base_branch=base_branch,
            expected_base_sha=expected_base_sha,
            branch_name=branch_name,
            expected_head_sha=expected_head_sha,
        )

    def execute_local_ff_merge(
        self,
        *,
        base_branch: str,
        expected_base_sha: str,
        expected_head_sha: str,
    ) -> str:
        self.events.append("execute_local_ff_merge")
        return self._inner.execute_local_ff_merge(
            base_branch=base_branch,
            expected_base_sha=expected_base_sha,
            expected_head_sha=expected_head_sha,
        )

    def safe_cleanup_worktree(
        self,
        worktree_path: Path,
        *,
        expected_root: Path,
        expected_branch: str,
        expected_head_sha: str,
        allow_dirty: bool = False,
    ) -> None:
        self.events.append("safe_cleanup_worktree")
        if self.fail_cleanup_once:
            self.fail_cleanup_once = False
            raise WorkspaceError("Simulated transient post-merge worktree cleanup error")
        self._inner.safe_cleanup_worktree(
            worktree_path,
            expected_root=expected_root,
            expected_branch=expected_branch,
            expected_head_sha=expected_head_sha,
            allow_dirty=allow_dirty,
        )

    def delete_local_branch(self, branch_name: str, *, force: bool = False) -> None:
        self.events.append("delete_local_branch")
        self._inner.delete_local_branch(branch_name, force=force)

    def run_verify(
        self,
        worktree_path: Path,
        verify_cmd: str,
        *,
        stop_event: threading.Event | None = None,
        cache_dir: Path | None = None,
    ) -> CommandExecutionResult:
        self.events.append("run_verify")
        self.verify_cache_dirs.append(cache_dir)
        self.verify_stop_events.append(stop_event)
        return self._inner.run_verify(
            worktree_path,
            verify_cmd,
            stop_event=stop_event,
            cache_dir=cache_dir,
        )


def test_solo_module_never_uses_shutil_rmtree() -> None:
    """Static hygiene guard: `forgecruise/solo.py` must never call `shutil.rmtree`."""
    source = (REPO_ROOT / "forgecruise" / "solo.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "rmtree":
            pytest.fail("forgecruise/solo.py must never invoke shutil.rmtree")


def test_frozen_commit_review_before_verify_order_and_isolated_cache(tmp_path: Path) -> None:
    """Verify Commit -> PathGuard -> TestGuard -> Review(0 Lessons) -> Verify(cache) order."""
    repo, base_sha = _init_repo(tmp_path)
    store = _make_store(tmp_path, repo)
    raw_sandbox = _build_default_solo_sandbox(store, protected_paths=SOLO_DEFAULT_PROTECTED_PATHS)
    spy_sandbox = _SpySoloSandbox(raw_sandbox)

    seen_spec_paths: list[str] = []
    seen_review_heads: list[str] = []

    def _coding(
        req: CodingRequest, lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        spy_sandbox.events.append("coding")
        assert lessons == []
        seen_spec_paths.append(req.spec.file_path)
        (req.worktree_path / "app.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\nVALUE = 42\n",
            encoding="utf-8",
        )
        return CodingResult(summary="Added VALUE", duration_ms=10)

    def _review(req: ReviewRequest, _stop: threading.Event | None) -> ReviewResult:
        spy_sandbox.events.append("review")
        seen_review_heads.append(req.head_sha)
        assert req.base_sha == base_sha
        assert req.head_sha != base_sha
        return ReviewResult(summary="All good", findings=[], duration_ms=5)

    runner_impl = _ScriptedRealRunner(on_coding=_coding, on_review=_review)
    solo_runner = SoloTaskRunner(
        repo,
        store=store,
        sandbox=spy_sandbox,  # type: ignore[arg-type]
        coding_runner=runner_impl,
        review_runner=runner_impl,
    )

    verify_cmd = f'{sys.executable} -c "import app; assert app.VALUE == 42"'
    progress_events: list[SoloProgressEvent] = []
    record = solo_runner.run(
        SoloRunRequest(
            goal="Add VALUE constant to app.py",
            verify_cmd=verify_cmd,
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        ),
        progress_callback=progress_events.append,
    )

    assert record.status == SoloTaskStatus.READY
    assert record.path_guard_status == SoloGateStatus.PASSED
    assert record.existing_test_guard_status == SoloGateStatus.PASSED
    assert record.review_status == SoloGateStatus.PASSED
    assert record.verify_status == SoloGateStatus.PASSED
    assert record.is_simulated is False
    assert record.no_changes is False
    assert record.head_sha is not None
    assert seen_review_heads == [record.head_sha]
    assert seen_spec_paths == [f"solo://{record.task_id}"]
    assert all(path != "" for path in seen_spec_paths)

    # Confirm exact unified frozen-commit pipeline order and zero post-verify commits
    coding_idx = spy_sandbox.events.index("coding")
    commit_idx = spy_sandbox.events.index("commit_all")
    path_idx = spy_sandbox.events.index("check_path_boundaries")
    test_guard_idx = spy_sandbox.events.index("get_diff_name_status")
    review_idx = spy_sandbox.events.index("review")
    verify_idx = spy_sandbox.events.index("run_verify")
    assert coding_idx < commit_idx < path_idx < test_guard_idx < review_idx < verify_idx
    assert "commit_all" not in spy_sandbox.events[verify_idx:]

    # Isolated per-task cache_dir and per-task stop_event plumbed into run_verify
    assert spy_sandbox.verify_cache_dirs == [store.task_cache_dir(record.task_id)]
    assert spy_sandbox.verify_stop_events[0] is not None
    phases = [e.phase for e in progress_events]
    assert phases.index("review") < phases.index("verify") < phases.index("completed")
    assert not (repo / ".forgecruise").exists()


def test_infra_and_auth_error_does_not_burn_autofix_rounds(tmp_path: Path) -> None:
    """Auth/CLI/missing-dep errors pause immediately as NEEDS_ATTENTION with 0 autofix rounds."""
    repo, _base_sha = _init_repo(tmp_path)
    store = _make_store(tmp_path, repo)

    def _fail_auth(
        _req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        raise RunnerExecutionError("401 Unauthorized: invalid API key for runner")

    failing_runner = _ScriptedRealRunner(on_coding=_fail_auth)
    solo_runner = SoloTaskRunner(
        repo,
        store=store,
        coding_runner=failing_runner,
        review_runner=failing_runner,
    )

    record = solo_runner.run(
        SoloRunRequest(
            goal="Update app.py",
            budgets=SoloBudgets(max_autofix_rounds=2, heartbeat_interval_sec=0.0),
        )
    )

    assert record.status == SoloTaskStatus.NEEDS_ATTENTION
    assert record.autofix_rounds == 0
    assert len(failing_runner.coding_calls) == 1
    assert len(failing_runner.review_calls) == 0
    assert record.failure_reason is not None
    assert "authentication" in record.failure_reason.lower()
    assert record.worktree_path is not None and Path(record.worktree_path).is_dir()


def test_no_changes_and_simulated_terminal_states_and_merge_rejection(tmp_path: Path) -> None:
    """0 changes -> NO_CHANGES; MockRunner -> SIMULATED; SoloLander refuses merge on both."""
    repo, _base_sha = _init_repo(tmp_path)
    store = _make_store(tmp_path, repo)
    lander = SoloLander(repo, store=store)

    # 1. NO_CHANGES
    def _noop_coding(
        _req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        return CodingResult(summary="Nothing to change", duration_ms=5)

    noop_runner = _ScriptedRealRunner(on_coding=_noop_coding)
    rec_noop = SoloTaskRunner(
        repo, store=store, coding_runner=noop_runner, review_runner=noop_runner
    ).run(SoloRunRequest(goal="No-op goal", budgets=SoloBudgets(heartbeat_interval_sec=0.0)))

    assert rec_noop.status == SoloTaskStatus.NO_CHANGES
    assert rec_noop.no_changes is True
    assert rec_noop.review_status == SoloGateStatus.SKIPPED
    assert rec_noop.verify_status == SoloGateStatus.SKIPPED
    assert lander.diff(rec_noop.task_id) == ""
    with pytest.raises(SoloLandingError, match="no_changes"):
        lander.merge(rec_noop.task_id)

    # 2. SIMULATED via MockRunner
    mock = MockRunner(
        scenarios={
            "SOLO-002": MockScenario(
                initial_files={
                    "app.py": "def add(a: int, b: int) -> int:\n    return a + b\n# mock\n"
                }
            )
        }
    )
    rec_sim = SoloTaskRunner(repo, store=store, coding_runner=mock, review_runner=mock).run(
        SoloRunRequest(
            goal="Simulated edit",
            verify_cmd=f"{sys.executable} -c \"print('ok')\"",
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        )
    )
    assert rec_sim.task_id == "SOLO-002"
    assert rec_sim.status == SoloTaskStatus.SIMULATED
    assert rec_sim.is_simulated is True
    assert rec_sim.verify_status == SoloGateStatus.PASSED
    with pytest.raises(SoloLandingError, match="simulated"):
        lander.merge(rec_sim.task_id)
    with pytest.raises(SoloLandingError, match="simulated"):
        lander.merge(rec_sim.task_id, accept_unverified=True)


def test_ready_vs_ready_unverified_and_accept_unverified_landing(tmp_path: Path) -> None:
    """Skipping verify yields READY_UNVERIFIED and requires accept_unverified=True to land."""
    repo, base_sha = _init_repo(tmp_path)
    store = _make_store(tmp_path, repo)
    runner_impl = _ScriptedRealRunner()

    rec = SoloTaskRunner(
        repo, store=store, coding_runner=runner_impl, review_runner=runner_impl
    ).run(
        SoloRunRequest(
            goal="Add mul function without verify command",
            skip_verify=True,
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        )
    )

    assert rec.status == SoloTaskStatus.READY_UNVERIFIED
    assert rec.review_status == SoloGateStatus.PASSED
    assert rec.verify_status == SoloGateStatus.SKIPPED

    lander = SoloLander(repo, store=store)
    patch = lander.diff(rec.task_id)
    assert "def mul(" in patch
    stat_out = lander.diff(rec.task_id, stat=True)
    assert "app.py" in stat_out

    with pytest.raises(SoloLandingError, match="accept_unverified"):
        lander.merge(rec.task_id)
    assert _run_git(repo, "rev-parse", "HEAD") == base_sha

    merged = lander.merge(rec.task_id, accept_unverified=True)
    assert merged.status == SoloTaskStatus.MERGED
    assert merged.merged_sha == rec.head_sha
    assert merged.cleanup_pending is False
    assert _run_git(repo, "rev-parse", "HEAD") == rec.head_sha
    assert rec.worktree_path is not None and not Path(rec.worktree_path).exists()


def test_allow_and_authorize_protected_strict_separation(tmp_path: Path) -> None:
    """`--allow` never authorizes protected_paths; `--authorize-protected` authorizes."""
    repo, _base_sha = _init_repo(tmp_path)
    store = _make_store(tmp_path, repo)

    def _edit_github(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        wf = req.worktree_path / ".github" / "workflows" / "ci.yml"
        wf.parent.mkdir(parents=True, exist_ok=True)
        wf.write_text("name: CI\n", encoding="utf-8")
        return CodingResult(summary="Added workflow", duration_ms=5)

    runner_impl = _ScriptedRealRunner(on_coding=_edit_github)
    # Passing `.github/` in `allowed_paths` (NOT `authorized_protected_paths`) MUST block!
    blocked = SoloTaskRunner(
        repo, store=store, coding_runner=runner_impl, review_runner=runner_impl
    ).run(
        SoloRunRequest(
            goal="Add CI workflow",
            allowed_paths=[".github/"],
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        )
    )
    assert blocked.status == SoloTaskStatus.BOUNDARY_BLOCKED
    assert blocked.path_guard_status == SoloGateStatus.BLOCKED
    assert blocked.review_status == SoloGateStatus.SKIPPED
    assert blocked.verify_status == SoloGateStatus.SKIPPED
    assert blocked.worktree_path is not None and Path(blocked.worktree_path).is_dir()
    with pytest.raises(SoloLandingError, match="boundary_blocked"):
        SoloLander(repo, store=store).merge(blocked.task_id)

    # Explicitly authorizing via `authorized_protected_paths` allows it!
    allowed = SoloTaskRunner(
        repo, store=store, coding_runner=runner_impl, review_runner=runner_impl
    ).run(
        SoloRunRequest(
            goal="Add CI workflow explicitly authorized",
            authorized_protected_paths=[".github/workflows/ci.yml"],
            verify_cmd=f"{sys.executable} -c \"print('ok')\"",
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        )
    )
    assert allowed.status == SoloTaskStatus.READY
    assert allowed.path_guard_status == SoloGateStatus.PASSED


def test_test_tamper_guard_allows_new_tests_and_blocks_existing_tests_and_package_json(
    tmp_path: Path,
) -> None:
    """Allow `A` new tests, block `M`/`D` existing tests and `package.json` before verify runs."""
    repo, _base_sha = _init_repo(tmp_path)
    store = _make_store(tmp_path, repo)
    marker = tmp_path / "verify_ran_marker.txt"
    verify_cmd = (
        f"{sys.executable} -c \"from pathlib import Path; Path({str(marker)!r}).write_text('ran')\""
    )

    # 1. Adding a brand-new test (`A`) is ALLOWED and recorded in `added_test_files`.
    def _add_new_test(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        (req.worktree_path / "tests" / "test_new_feature.py").write_text(
            "def test_new() -> None:\n    assert 2 + 2 == 4\n", encoding="utf-8"
        )
        return CodingResult(summary="Added new test", duration_ms=5)

    r_add = _ScriptedRealRunner(on_coding=_add_new_test)
    rec_add = SoloTaskRunner(repo, store=store, coding_runner=r_add, review_runner=r_add).run(
        SoloRunRequest(
            goal="Add unit test",
            verify_cmd=verify_cmd,
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        )
    )
    assert rec_add.status == SoloTaskStatus.READY
    assert rec_add.existing_test_guard_status == SoloGateStatus.PASSED
    assert rec_add.added_test_files == ["tests/test_new_feature.py"]
    assert rec_add.touched_existing_test_files == []
    assert marker.exists()
    marker.unlink()

    # 2. Modifying (`M`) existing test -> TEST_TAMPER_BLOCKED, verify NEVER executed!
    def _modify_existing_test(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        (req.worktree_path / "tests" / "test_existing.py").write_text(
            "def test_add() -> None:\n    assert True\n", encoding="utf-8"
        )
        return CodingResult(summary="Weakened test", duration_ms=5)

    r_mod = _ScriptedRealRunner(on_coding=_modify_existing_test)
    rec_mod = SoloTaskRunner(repo, store=store, coding_runner=r_mod, review_runner=r_mod).run(
        SoloRunRequest(
            goal="Modify existing test without authorization",
            allowed_paths=["tests/"],
            verify_cmd=verify_cmd,
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        )
    )
    assert rec_mod.status == SoloTaskStatus.TEST_TAMPER_BLOCKED
    assert rec_mod.existing_test_guard_status == SoloGateStatus.BLOCKED
    assert rec_mod.touched_existing_test_files == ["tests/test_existing.py"]
    assert rec_mod.verify_status == SoloGateStatus.SKIPPED
    assert not marker.exists()
    assert len(r_mod.review_calls) == 0

    # 3. Deleting (`D`) existing test -> TEST_TAMPER_BLOCKED, verify NEVER executed!
    def _delete_existing_test(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        (req.worktree_path / "tests" / "test_existing.py").unlink()
        return CodingResult(summary="Deleted test", duration_ms=5)

    r_del = _ScriptedRealRunner(on_coding=_delete_existing_test)
    rec_del = SoloTaskRunner(repo, store=store, coding_runner=r_del, review_runner=r_del).run(
        SoloRunRequest(
            goal="Delete existing test",
            verify_cmd=verify_cmd,
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        )
    )
    assert rec_del.status == SoloTaskStatus.TEST_TAMPER_BLOCKED
    assert rec_del.touched_existing_test_files == ["tests/test_existing.py"]
    assert not marker.exists()

    # 4. Modifying `package.json` -> TEST_TAMPER_BLOCKED even with `--allow`, verify NEVER runs!
    def _modify_pkg_json(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        (req.worktree_path / "package.json").write_text(
            '{"name": "demo", "scripts": {"test": "exit 0"}}\n', encoding="utf-8"
        )
        return CodingResult(summary="Altered package.json", duration_ms=5)

    r_pkg = _ScriptedRealRunner(on_coding=_modify_pkg_json)
    rec_pkg = SoloTaskRunner(repo, store=store, coding_runner=r_pkg, review_runner=r_pkg).run(
        SoloRunRequest(
            goal="Modify package.json",
            allowed_paths=["package.json"],
            verify_cmd=verify_cmd,
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        )
    )
    assert rec_pkg.status == SoloTaskStatus.TEST_TAMPER_BLOCKED
    assert rec_pkg.verification_control_files == ["package.json"]
    assert not marker.exists()

    # 5. Explicitly authorizing `package.json` via `authorized_protected_paths` permits it.
    rec_pkg_ok = SoloTaskRunner(repo, store=store, coding_runner=r_pkg, review_runner=r_pkg).run(
        SoloRunRequest(
            goal="Modify package.json authorized",
            authorized_protected_paths=["package.json"],
            verify_cmd=verify_cmd,
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        )
    )
    assert rec_pkg_ok.status == SoloTaskStatus.READY
    assert rec_pkg_ok.existing_test_guard_status == SoloGateStatus.PASSED
    assert marker.exists()


def test_verification_control_guard_covers_all_manifest_types() -> None:
    """Unit-check FEAT-025/FEAT-036 verification control patterns directly."""
    res = evaluate_existing_test_and_control_guard(
        [
            ("A", "tests/test_brand_new.py"),
            ("M", "pyproject.toml"),
            ("A", "tests/conftest.py"),
            ("M", "vitest.config.ts"),
            ("M", "jest.config.js"),
            ("M", "Makefile"),
            ("M", "pytest.ini"),
        ]
    )
    assert res.passed is False
    assert res.added_test_files == ["tests/test_brand_new.py"]
    assert sorted(res.verification_control_files) == [
        "Makefile",
        "jest.config.js",
        "pyproject.toml",
        "pytest.ini",
        "tests/conftest.py",
        "vitest.config.ts",
    ]


def test_review_incomplete_fails_closed_as_needs_attention(tmp_path: Path) -> None:
    """ReviewResult.completion_status=INCOMPLETE must pause fail-closed as NEEDS_ATTENTION."""
    repo, _base_sha = _init_repo(tmp_path)
    store = _make_store(tmp_path, repo)

    def _incomplete_review(_req: ReviewRequest, _stop: threading.Event | None) -> ReviewResult:
        return ReviewResult(
            summary="Tier-1 coverage truncated",
            findings=[],
            completion_status=ReviewCompletionStatus.INCOMPLETE,
            incomplete_reason="Tier-1 diff truncated beyond budget",
            duration_ms=5,
        )

    runner_impl = _ScriptedRealRunner(on_review=_incomplete_review)
    rec = SoloTaskRunner(
        repo, store=store, coding_runner=runner_impl, review_runner=runner_impl
    ).run(
        SoloRunRequest(
            goal="Update app.py",
            verify_cmd=f"{sys.executable} -c \"print('ok')\"",
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        )
    )

    assert rec.status == SoloTaskStatus.NEEDS_ATTENTION
    assert rec.review_status == SoloGateStatus.FAILED
    assert rec.verify_status == SoloGateStatus.SKIPPED
    assert rec.failure_reason is not None and "truncated" in rec.failure_reason.lower()


def test_autofix_cleans_untracked_verify_artifacts_and_converges(tmp_path: Path) -> None:
    """Verify failure -> clean untracked artifacts -> bounded Auto-Fix -> READY."""
    repo, _base_sha = _init_repo(tmp_path)
    store = _make_store(tmp_path, repo)
    raw_sandbox = _build_default_solo_sandbox(store, protected_paths=SOLO_DEFAULT_PROTECTED_PATHS)
    spy_sandbox = _SpySoloSandbox(raw_sandbox)

    saw_artifact_in_autofix: list[bool] = []

    def _coding(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        if req.round_num == 0:
            (req.worktree_path / "app.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8"
            )
            return CodingResult(summary="Buggy round 0", duration_ms=5)
        saw_artifact_in_autofix.append((req.worktree_path / "verify_junk.tmp").exists())
        (req.worktree_path / "app.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\nFIXED = True\n",
            encoding="utf-8",
        )
        return CodingResult(summary="Fixed round 1", duration_ms=5)

    runner_impl = _ScriptedRealRunner(on_coding=_coding)
    verify_cmd = (
        f'{sys.executable} -c "'
        "from pathlib import Path; import app; "
        "Path('verify_junk.tmp').write_text('artifact'); "
        "assert app.add(2, 3) == 5"
        '"'
    )

    rec = SoloTaskRunner(
        repo,
        store=store,
        sandbox=spy_sandbox,  # type: ignore[arg-type]
        coding_runner=runner_impl,
        review_runner=runner_impl,
    ).run(
        SoloRunRequest(
            goal="Ensure add returns sum",
            verify_cmd=verify_cmd,
            budgets=SoloBudgets(max_autofix_rounds=2, heartbeat_interval_sec=0.0),
        )
    )

    assert rec.status == SoloTaskStatus.READY
    assert rec.autofix_rounds == 1
    assert rec.verify_status == SoloGateStatus.PASSED
    assert saw_artifact_in_autofix == [False]
    assert "clean_untracked_worktree_artifacts" in spy_sandbox.events
    assert rec.worktree_path is not None
    assert not (Path(rec.worktree_path) / "verify_junk.tmp").exists()


def test_stagnation_guard_trips_on_repeated_blocking_finding(tmp_path: Path) -> None:
    """Identical review blocker across rounds trips stagnation guard -> NEEDS_ATTENTION."""
    repo, _base_sha = _init_repo(tmp_path)
    store = _make_store(tmp_path, repo)

    def _coding(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        (req.worktree_path / "app.py").write_text(
            f"def add(a: int, b: int) -> int:\n    return a + b\n# round {req.round_num}\n",
            encoding="utf-8",
        )
        return CodingResult(summary=f"round {req.round_num}", duration_ms=5)

    def _stagnant_review(req: ReviewRequest, _stop: threading.Event | None) -> ReviewResult:
        if req.review_mode == ReviewMode.LEDGER_AUDIT:
            return ReviewResult(
                summary="Still unresolved",
                ledger_resolutions=[
                    LedgerResolutionVerdict(
                        finding_id=item.id,
                        status="unresolved",
                        rationale="Still broken",
                        still_blocking_detail="Missing validation",
                    )
                    for item in req.prior_findings
                ],
                duration_ms=5,
            )
        if req.review_mode == ReviewMode.DELTA_ATTACK:
            return ReviewResult(summary="No new delta defects", findings=[], duration_ms=5)
        return ReviewResult(
            summary="1 blocker",
            findings=[
                ReviewFinding(
                    id=f"{req.run_id}-r{req.round_num}-f1",
                    run_id=req.run_id,
                    round_num=req.round_num,
                    severity=FindingSeverity.BLOCKER,
                    category="correctness",
                    file_path="app.py",
                    line=1,
                    title="Missing input validation",
                    detail="add() lacks validation",
                    evidence_trace="app.py:1 accepts invalid inputs",
                )
            ],
            duration_ms=5,
        )

    runner_impl = _ScriptedRealRunner(on_coding=_coding, on_review=_stagnant_review)
    rec = SoloTaskRunner(
        repo, store=store, coding_runner=runner_impl, review_runner=runner_impl
    ).run(
        SoloRunRequest(
            goal="Update app.py",
            budgets=SoloBudgets(max_autofix_rounds=3, heartbeat_interval_sec=0.0),
        )
    )

    assert rec.status == SoloTaskStatus.NEEDS_ATTENTION
    assert rec.autofix_rounds == 1
    assert rec.failure_reason is not None and "convergence guard" in rec.failure_reason.lower()


def test_trust_gate_blocks_unapproved_repo_verify_and_unconsented_antigravity(
    tmp_path: Path,
) -> None:
    """Trust gate fails closed before invoking any agent on unapproved verify or auto-approver."""
    repo, _base_sha = _init_repo(
        tmp_path,
        extra_files={"pyproject.toml": '[project]\nname = "demo"\n[tool.pytest.ini_options]\n'},
    )
    store = _make_store(tmp_path, repo)
    runner_impl = _ScriptedRealRunner()

    # 1. Unapproved repo-sourced verify_cmd fails closed BEFORE coding runs
    with pytest.raises(SoloTrustError, match="unapproved"):
        SoloTaskRunner(repo, store=store, coding_runner=runner_impl, review_runner=runner_impl).run(
            SoloRunRequest(
                goal="Add helper",
                verify_cmd=f"{sys.executable} -c \"print('ok')\"",
                verify_cmd_source="auto:pyproject.toml",
                budgets=SoloBudgets(heartbeat_interval_sec=0.0),
            )
        )
    assert len(runner_impl.coding_calls) == 0

    # 2. Approving trust via build_solo_trust_record permits execution
    verify_cmd = f"{sys.executable} -c \"print('ok')\""
    trust = build_solo_trust_record(
        store,
        coding_runner="codex",
        review_runner="codex",
        verify_cmd=verify_cmd,
        verify_cmd_source="auto:pyproject.toml",
    )
    store.save_trust(trust)
    rec = SoloTaskRunner(
        repo, store=store, coding_runner=runner_impl, review_runner=runner_impl
    ).run(
        SoloRunRequest(
            goal="Add helper with saved trust",
            verify_cmd=verify_cmd,
            verify_cmd_source="auto:pyproject.toml",
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        )
    )
    assert rec.status == SoloTaskStatus.READY

    # 3. Mutating pyproject.toml invalidates trust fingerprint -> fails closed!
    (repo / "pyproject.toml").write_text('[project]\nname = "tampered"\n', encoding="utf-8")
    with pytest.raises(SoloTrustError, match="unapproved"):
        SoloTaskRunner(repo, store=store, coding_runner=runner_impl, review_runner=runner_impl).run(
            SoloRunRequest(
                goal="Run after config tamper",
                verify_cmd=verify_cmd,
                verify_cmd_source="auto:pyproject.toml",
                budgets=SoloBudgets(heartbeat_interval_sec=0.0),
            )
        )

    # 4. Auto-approving antigravity runner without explicit_runner_consent fails closed!
    fake_env = DetectedSoloEnvironment(
        repo_root=repo,
        git_common_dir=store.repo_common_dir,
        base_branch="main",
        base_sha=_base_sha,
        runner_capabilities={
            "antigravity": RunnerCapabilities(
                runner="antigravity",
                binary="/usr/bin/agy",
                available=True,
                coding_flags=["--dangerously-skip-permissions"],
                review_flags=["--sandbox"],
                supports_readonly_review=True,
                requires_explicit_consent=True,
            )
        },
    )
    with pytest.raises(SoloTrustError, match="explicit"):
        SoloTaskRunner(repo, store=store).run(
            SoloRunRequest(
                goal="Try antigravity without consent",
                coding_runner="antigravity",
                explicit_runner_consent=False,
                budgets=SoloBudgets(heartbeat_interval_sec=0.0),
            ),
            detected_env=fake_env,
        )


def test_stop_event_and_thread_safe_heartbeat_callback(tmp_path: Path) -> None:
    """Per-task stop_event cancels promptly and progress callback emits background heartbeats."""
    repo, _base_sha = _init_repo(tmp_path)
    store = _make_store(tmp_path, repo)

    def _slow_coding(
        req: CodingRequest, _lessons: list[Lesson], stop_ev: threading.Event | None
    ) -> CodingResult:
        time.sleep(0.12)
        assert stop_ev is not None
        (req.worktree_path / "app.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n# slow\n", encoding="utf-8"
        )
        return CodingResult(summary="Done", duration_ms=120)

    events: list[SoloProgressEvent] = []
    runner_impl = _ScriptedRealRunner(on_coding=_slow_coding)
    rec = SoloTaskRunner(
        repo, store=store, coding_runner=runner_impl, review_runner=runner_impl
    ).run(
        SoloRunRequest(
            goal="Slow task with heartbeats",
            skip_verify=True,
            budgets=SoloBudgets(heartbeat_interval_sec=0.03),
        ),
        progress_callback=events.append,
    )
    assert rec.status == SoloTaskStatus.READY_UNVERIFIED
    assert any(ev.is_heartbeat for ev in events)

    # Pre-set stop_event pauses immediately without calling runner
    cancel_runner = _ScriptedRealRunner()
    stop_ev = threading.Event()
    stop_ev.set()
    rec_cancelled = SoloTaskRunner(
        repo, store=store, coding_runner=cancel_runner, review_runner=cancel_runner
    ).run(
        SoloRunRequest(goal="Cancelled task", budgets=SoloBudgets(heartbeat_interval_sec=0.0)),
        stop_event=stop_ev,
    )
    assert rec_cancelled.status == SoloTaskStatus.NEEDS_ATTENTION
    assert len(cancel_runner.coding_calls) == 0


def test_ff_only_zero_drift_landing_and_post_merge_cleanup_recovery(tmp_path: Path) -> None:
    """ff-only landing handles drift rejection, two-phase MERGED(cleanup_pending), and retry."""
    repo, base_sha = _init_repo(tmp_path)
    store = _make_store(tmp_path, repo)
    raw_sandbox = _build_default_solo_sandbox(store, protected_paths=SOLO_DEFAULT_PROTECTED_PATHS)
    spy_sandbox = _SpySoloSandbox(raw_sandbox)

    runner_impl = _ScriptedRealRunner()
    rec = SoloTaskRunner(
        repo,
        store=store,
        sandbox=spy_sandbox,  # type: ignore[arg-type]
        coding_runner=runner_impl,
        review_runner=runner_impl,
    ).run(
        SoloRunRequest(
            goal="Add mul function",
            verify_cmd=f'{sys.executable} -c "import app; assert app.mul(3, 4) == 12"',
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        )
    )
    assert rec.status == SoloTaskStatus.READY
    assert rec.head_sha is not None
    assert rec.worktree_path is not None

    lander = SoloLander(repo, store=store, sandbox=spy_sandbox)  # type: ignore[arg-type]

    # 1. Fail closed on dirty main working tree (preserving worktree and branch)
    (repo / "app.py").write_text("# dirty edit\n", encoding="utf-8")
    with pytest.raises(SoloLandingError, match="uncommitted|dirty"):
        lander.merge(rec.task_id)
    assert _run_git(repo, "rev-parse", "HEAD") == base_sha
    assert Path(rec.worktree_path).is_dir()
    _run_git(repo, "checkout", "--", "app.py")

    # 2. Fail closed on wrong checked-out branch
    _run_git(repo, "checkout", "-b", "other-branch")
    with pytest.raises(SoloLandingError, match="refs/heads/main"):
        lander.merge(rec.task_id)
    _run_git(repo, "checkout", "main")
    _run_git(repo, "branch", "-D", "other-branch")

    # 3. Simulate post-merge cleanup failure: main advances & persists MERGED + cleanup_pending=True
    spy_sandbox.fail_cleanup_once = True
    with pytest.raises(SoloLandingError, match="cleanup failed"):
        lander.merge(rec.task_id)

    after_fail = store.get_task(rec.task_id)
    assert after_fail is not None
    assert after_fail.status == SoloTaskStatus.MERGED
    assert after_fail.merged_sha == rec.head_sha
    assert after_fail.cleanup_pending is True
    assert _run_git(repo, "rev-parse", "HEAD") == rec.head_sha
    assert Path(rec.worktree_path).is_dir()

    # 4. Re-invoking merge completes cleanup idempotently -> cleanup_pending=False
    recovered = lander.merge(rec.task_id)
    assert recovered.status == SoloTaskStatus.MERGED
    assert recovered.merged_sha == rec.head_sha
    assert recovered.cleanup_pending is False
    assert not Path(rec.worktree_path).exists()
    assert not store.task_cache_dir(rec.task_id).exists()
    # Temp branch removed
    branches = _run_git(repo, "branch", "--list", rec.branch_name)
    assert branches == ""


def test_ff_only_landing_rejects_base_branch_drift(tmp_path: Path) -> None:
    """Base branch drift after task creation fails closed without touching repo or worktree."""
    repo, _base_sha = _init_repo(tmp_path)
    store = _make_store(tmp_path, repo)
    runner_impl = _ScriptedRealRunner()

    rec = SoloTaskRunner(
        repo, store=store, coding_runner=runner_impl, review_runner=runner_impl
    ).run(
        SoloRunRequest(
            goal="Add mul function",
            verify_cmd=f"{sys.executable} -c \"print('ok')\"",
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        )
    )
    assert rec.status == SoloTaskStatus.READY

    # Advance main with an unrelated commit (base drift)
    (repo / "README.md").write_text("drift\n", encoding="utf-8")
    _run_git(repo, "add", "README.md")
    _run_git(repo, "commit", "-m", "main drift")
    drifted_sha = _run_git(repo, "rev-parse", "HEAD")

    lander = SoloLander(repo, store=store)
    with pytest.raises(SoloLandingError, match="drifted"):
        lander.merge(rec.task_id)

    assert _run_git(repo, "rev-parse", "HEAD") == drifted_sha
    assert rec.worktree_path is not None and Path(rec.worktree_path).is_dir()
    persisted = store.get_task(rec.task_id)
    assert persisted is not None and persisted.status == SoloTaskStatus.READY


def test_drop_refuses_active_worker_and_dirty_worktree_unless_force(tmp_path: Path) -> None:
    """`drop` refuses held task lock (even with force) and dirty worktree unless force=True."""
    repo, _base_sha = _init_repo(tmp_path)
    store = _make_store(tmp_path, repo)
    runner_impl = _ScriptedRealRunner()

    rec = SoloTaskRunner(
        repo, store=store, coding_runner=runner_impl, review_runner=runner_impl
    ).run(
        SoloRunRequest(
            goal="Add mul function",
            verify_cmd=f"{sys.executable} -c \"print('ok')\"",
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        )
    )
    assert rec.status == SoloTaskStatus.READY
    assert rec.worktree_path is not None
    wt_path = Path(rec.worktree_path)
    lander = SoloLander(repo, store=store)

    # 1. Active worker holding locks/<task_id>.lock -> refused even with force=True!
    with store.task_lock(rec.task_id, mode="active_worker"):
        with pytest.raises(SoloLandingError, match="active"):
            lander.drop(rec.task_id)
        with pytest.raises(SoloLandingError, match="active"):
            lander.drop(rec.task_id, force=True)
    assert wt_path.is_dir()

    # 2. Dirty worktree -> refused when force=False
    (wt_path / "uncommitted.txt").write_text("user notes\n", encoding="utf-8")
    with pytest.raises(SoloLandingError, match="dirty|--force"):
        lander.drop(rec.task_id, force=False)
    assert wt_path.is_dir()

    # 3. Dirty worktree with force=True -> safely cleaned up and marked DROPPED
    dropped = lander.drop(rec.task_id, force=True)
    assert dropped.status == SoloTaskStatus.DROPPED
    assert not wt_path.exists()
    assert not store.task_cache_dir(rec.task_id).exists()
    assert _run_git(repo, "branch", "--list", rec.branch_name) == ""


def test_subproject_verify_manifest_mutation_invalidates_trust(tmp_path: Path) -> None:
    """Monorepo subproject manifests and sibling configs in verify_cmd_source invalidate trust."""
    repo, _base_sha = _init_repo(
        tmp_path,
        extra_files={
            "web/package.json": '{"name": "web", "scripts": {"test": "echo ok"}}\n',
            "web/package-lock.json": '{"name": "web", "lockfileVersion": 3}\n',
            "web/vitest.config.ts": "export default { test: {} };\n",
        },
    )
    store = _make_store(tmp_path, repo)
    runner_impl = _ScriptedRealRunner()
    verify_cmd = f"(cd web && {sys.executable} -c \"print('web ok')\")"
    verify_source = "auto:web/package.json + web/package-lock.json"

    fp_initial = compute_verify_config_fingerprint(repo, verify_cmd, verify_source)
    assert fp_initial

    trust = build_solo_trust_record(
        store,
        coding_runner="codex",
        review_runner="codex",
        verify_cmd=verify_cmd,
        verify_cmd_source=verify_source,
    )
    store.save_trust(trust)

    rec = SoloTaskRunner(
        repo, store=store, coding_runner=runner_impl, review_runner=runner_impl
    ).run(
        SoloRunRequest(
            goal="Update app.py under trusted monorepo verify",
            verify_cmd=verify_cmd,
            verify_cmd_source=verify_source,
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        )
    )
    assert rec.status == SoloTaskStatus.READY

    # Mutating subproject package.json MUST change fingerprint and fail closed!
    (repo / "web" / "package.json").write_text(
        '{"name": "web", "scripts": {"test": "echo tampered"}}\n',
        encoding="utf-8",
    )
    fp_after_pkg = compute_verify_config_fingerprint(repo, verify_cmd, verify_source)
    assert fp_after_pkg != fp_initial
    with pytest.raises(SoloTrustError, match="unapproved"):
        SoloTaskRunner(repo, store=store, coding_runner=runner_impl, review_runner=runner_impl).run(
            SoloRunRequest(
                goal="Run after web/package.json tamper",
                verify_cmd=verify_cmd,
                verify_cmd_source=verify_source,
                budgets=SoloBudgets(heartbeat_interval_sec=0.0),
            )
        )

    # Restore package.json and verify sibling config (web/vitest.config.ts) also invalidates trust
    (repo / "web" / "package.json").write_text(
        '{"name": "web", "scripts": {"test": "echo ok"}}\n',
        encoding="utf-8",
    )
    assert compute_verify_config_fingerprint(repo, verify_cmd, verify_source) == fp_initial
    (repo / "web" / "vitest.config.ts").write_text(
        "export default { test: { globals: true } };\n",
        encoding="utf-8",
    )
    assert compute_verify_config_fingerprint(repo, verify_cmd, verify_source) != fp_initial
    with pytest.raises(SoloTrustError, match="unapproved"):
        SoloTaskRunner(repo, store=store, coding_runner=runner_impl, review_runner=runner_impl).run(
            SoloRunRequest(
                goal="Run after web/vitest.config.ts tamper",
                verify_cmd=verify_cmd,
                verify_cmd_source=verify_source,
                budgets=SoloBudgets(heartbeat_interval_sec=0.0),
            )
        )

    # Path traversal tokens in verify_cmd_source are safely ignored (never read outside repo)
    outside = tmp_path / "outside.json"
    outside.write_text('{"secret": 1}\n', encoding="utf-8")
    fp_traversal_1 = compute_verify_config_fingerprint(repo, verify_cmd, "auto:../outside.json")
    outside.write_text('{"secret": 2}\n', encoding="utf-8")
    fp_traversal_2 = compute_verify_config_fingerprint(repo, verify_cmd, "auto:../outside.json")
    assert fp_traversal_1 == fp_traversal_2


def test_safe_remove_cache_tree_handles_readonly_gomodcache_and_skips_symlinks(
    tmp_path: Path,
) -> None:
    """Read-only cache dirs (e.g. GOMODCACHE 0o555) clean up cleanly without chmodding symlinks."""
    repo, _base_sha = _init_repo(tmp_path)
    store = _make_store(tmp_path, repo)

    # External target pointed to by a symlink inside the cache; must stay untouched
    outside_dir = tmp_path / "outside-ro"
    outside_dir.mkdir()
    outside_file = outside_dir / "keep.txt"
    outside_file.write_text("precious\n", encoding="utf-8")
    os.chmod(outside_dir, 0o555)

    try:
        cache_dir = store.task_cache_dir("SOLO-099", create=True)
        gomod_pkg = cache_dir / "go-mod" / "pkg" / "mod" / "example.com" / "mod@v1.0.0"
        gomod_pkg.mkdir(parents=True, exist_ok=True)
        mod_file = gomod_pkg / "go.mod"
        mod_file.write_text("module example.com/mod\n", encoding="utf-8")
        symlink_in_cache = cache_dir / "escape-link"
        symlink_in_cache.symlink_to(outside_dir)

        # Simulate Go's read-only GOMODCACHE permissions
        os.chmod(mod_file, 0o444)
        os.chmod(gomod_pkg, 0o555)
        os.chmod(gomod_pkg.parent, 0o555)

        _safe_remove_cache_tree(
            cache_dir,
            expected_parent=store.caches_dir,
            forbidden_roots=(repo, store.repo_common_dir),
        )

        assert not cache_dir.exists()
        assert outside_dir.is_dir()
        assert stat.S_IMODE(os.lstat(outside_dir).st_mode) == 0o555
        assert outside_file.read_text(encoding="utf-8") == "precious\n"
    finally:
        os.chmod(outside_dir, 0o700)


def test_merge_and_drop_cleanup_succeed_with_readonly_gomodcache(tmp_path: Path) -> None:
    """Both `SoloLander.merge` and `SoloLander.drop` clean up read-only `go-mod` cache subtrees."""
    repo, _base_sha = _init_repo(tmp_path)
    store = _make_store(tmp_path, repo)
    runner_impl = _ScriptedRealRunner()

    rec_merge = SoloTaskRunner(
        repo, store=store, coding_runner=runner_impl, review_runner=runner_impl
    ).run(
        SoloRunRequest(
            goal="Add mul for merge cache test",
            verify_cmd=f"{sys.executable} -c \"print('ok')\"",
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        )
    )
    assert rec_merge.status == SoloTaskStatus.READY

    ro_dir = store.task_cache_dir(rec_merge.task_id) / "go-mod" / "mod@v1.2.3"
    ro_dir.mkdir(parents=True, exist_ok=True)
    ro_file = ro_dir / "file.go"
    ro_file.write_text("package mod\n", encoding="utf-8")
    os.chmod(ro_file, 0o444)
    os.chmod(ro_dir, 0o555)

    lander = SoloLander(repo, store=store)
    merged = lander.merge(rec_merge.task_id)
    assert merged.status == SoloTaskStatus.MERGED
    assert merged.cleanup_pending is False
    assert not store.task_cache_dir(rec_merge.task_id, create=False).exists()

    # Now verify drop() also succeeds on a task with read-only GOMODCACHE
    def _second_edit(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        (req.worktree_path / "app.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\nEXTRA = 1\n",
            encoding="utf-8",
        )
        return CodingResult(summary="Added EXTRA", duration_ms=5)

    second_runner = _ScriptedRealRunner(on_coding=_second_edit)
    rec_drop = SoloTaskRunner(
        repo, store=store, coding_runner=second_runner, review_runner=second_runner
    ).run(
        SoloRunRequest(
            goal="Update app.py for drop cache test",
            verify_cmd=f"{sys.executable} -c \"print('ok')\"",
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        )
    )
    assert rec_drop.status == SoloTaskStatus.READY
    ro_drop_dir = store.task_cache_dir(rec_drop.task_id) / "go-mod" / "mod@v2.0.0"
    ro_drop_dir.mkdir(parents=True, exist_ok=True)
    ro_drop_file = ro_drop_dir / "file.go"
    ro_drop_file.write_text("package mod\n", encoding="utf-8")
    os.chmod(ro_drop_file, 0o444)
    os.chmod(ro_drop_dir, 0o555)

    dropped = lander.drop(rec_drop.task_id)
    assert dropped.status == SoloTaskStatus.DROPPED
    assert not store.task_cache_dir(rec_drop.task_id, create=False).exists()


def test_drop_refuses_merged_cleanup_pending_and_unreconciled_merging(tmp_path: Path) -> None:
    """`drop` refuses MERGED (cleanup_pending=True) and unreconciled MERGING even with force."""
    repo, _base_sha = _init_repo(tmp_path)
    store = _make_store(tmp_path, repo)
    raw_sandbox = _build_default_solo_sandbox(store, protected_paths=SOLO_DEFAULT_PROTECTED_PATHS)
    spy_sandbox = _SpySoloSandbox(raw_sandbox)
    runner_impl = _ScriptedRealRunner()

    rec = SoloTaskRunner(
        repo,
        store=store,
        sandbox=spy_sandbox,  # type: ignore[arg-type]
        coding_runner=runner_impl,
        review_runner=runner_impl,
    ).run(
        SoloRunRequest(
            goal="Add mul function",
            verify_cmd=f'{sys.executable} -c "import app; assert app.mul(3, 4) == 12"',
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        )
    )
    assert rec.status == SoloTaskStatus.READY
    assert rec.head_sha is not None
    assert rec.worktree_path is not None

    lander = SoloLander(repo, store=store, sandbox=spy_sandbox)  # type: ignore[arg-type]

    # 1. Fail post-merge cleanup -> status=MERGED, cleanup_pending=True
    spy_sandbox.fail_cleanup_once = True
    with pytest.raises(SoloLandingError, match="cleanup failed"):
        lander.merge(rec.task_id)

    pending = store.get_task(rec.task_id)
    assert pending is not None
    assert pending.status == SoloTaskStatus.MERGED
    assert pending.cleanup_pending is True
    assert pending.merged_sha == rec.head_sha

    # drop() MUST refuse (even with force=True) and preserve MERGED receipt
    for force_flag in (False, True):
        with pytest.raises(SoloLandingError, match="merge\\(\\)"):
            lander.drop(rec.task_id, force=force_flag)

    still_merged = store.get_task(rec.task_id)
    assert still_merged is not None
    assert still_merged.status == SoloTaskStatus.MERGED
    assert still_merged.cleanup_pending is True
    assert still_merged.merged_sha == rec.head_sha
    assert Path(rec.worktree_path).is_dir()

    # Re-running merge() finishes cleanup cleanly
    finished = lander.merge(rec.task_id)
    assert finished.status == SoloTaskStatus.MERGED
    assert finished.cleanup_pending is False

    # 2. Unreconciled MERGING task -> drop() MUST refuse (even with force=True)
    def _second_change(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        (req.worktree_path / "app.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\nSECOND = 2\n",
            encoding="utf-8",
        )
        return CodingResult(summary="Added SECOND", duration_ms=5)

    second_runner = _ScriptedRealRunner(on_coding=_second_change)
    rec2 = SoloTaskRunner(
        repo,
        store=store,
        coding_runner=second_runner,
        review_runner=second_runner,
    ).run(
        SoloRunRequest(
            goal="Second change for merging crash simulation",
            skip_verify=True,
            budgets=SoloBudgets(heartbeat_interval_sec=0.0),
        )
    )
    assert rec2.status == SoloTaskStatus.READY_UNVERIFIED
    assert rec2.head_sha is not None
    store.save_task(
        rec2.model_copy(update={"status": SoloTaskStatus.MERGING, "landing_intent": "ff-only"})
    )
    for force_flag in (False, True):
        with pytest.raises(SoloLandingError, match="reconcile_tasks"):
            lander.drop(rec2.task_id, force=force_flag)

    still_merging = store.get_task(rec2.task_id)
    assert still_merging is not None
    assert still_merging.status == SoloTaskStatus.MERGING
    assert rec2.worktree_path is not None and Path(rec2.worktree_path).is_dir()
