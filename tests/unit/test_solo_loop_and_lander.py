"""Unit tests for L0 Solo frozen-commit quality loop (`SoloTaskRunner`) and `SoloLander`."""

from __future__ import annotations

import ast
import os
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from forgecruise.config import ReviewPolicyConfig, RunnerKind
from forgecruise.detect import DetectedSoloEnvironment, RunnerCapabilities, detect_solo_environment
from forgecruise.models import (
    CodingRequest,
    CodingResult,
    CommandExecutionResult,
    FindingSeverity,
    Lesson,
    PathBoundaryCheck,
    ReviewCompletionStatus,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    SpecContract,
)
from forgecruise.runners._protocol import RunnerExecutionError
from forgecruise.runners.mock import MockRunner, MockScenario
from forgecruise.solo import (
    SOLO_DEFAULT_PROTECTED_PATHS,
    SoloLander,
    SoloLandingError,
    SoloPreconditionError,
    SoloProgressEvent,
    SoloRunOptions,
    SoloTaskRunner,
    SoloTrustError,
    compute_verify_config_fingerprint,
    evaluate_test_tamper_guard,
)
from forgecruise.solo_store import (
    ENV_SOLO_STATE_DIR,
    SoloGateStatus,
    SoloStore,
    SoloTaskStatus,
    SoloTrustRecord,
)
from forgecruise.workspace import GitWorktreeSandbox, WorkspaceError

REPO_ROOT = Path(__file__).resolve().parents[2]


def _git(cwd: Path, *args: str) -> str:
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


def _init_repo(repo_dir: Path, *, with_package_json: bool = False) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Solo Test")
    _git(repo_dir, "config", "user.email", "solo@example.com")
    (repo_dir / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["."]\n',
        encoding="utf-8",
    )
    (repo_dir / "app").mkdir(exist_ok=True)
    (repo_dir / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "app" / "service.py").write_text(
        'def greet(name: str) -> str:\n    return f"hello {name}"\n',
        encoding="utf-8",
    )
    (repo_dir / "tests").mkdir(exist_ok=True)
    (repo_dir / "tests" / "test_service.py").write_text(
        "from app.service import greet\n\n\n"
        "def test_greet() -> None:\n"
        "    assert greet('world') == 'hello world'\n",
        encoding="utf-8",
    )
    (repo_dir / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (repo_dir / ".github" / "workflows" / "ci.yml").write_text("name: ci\n", encoding="utf-8")
    if with_package_json:
        (repo_dir / "package.json").write_text(
            '{"name": "demo", "scripts": {"test": "echo ok"}}\n',
            encoding="utf-8",
        )
    (repo_dir / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "initial commit")
    return _git(repo_dir, "rev-parse", "HEAD")


def _make_store(tmp_path: Path, repo_dir: Path) -> SoloStore:
    state_root = tmp_path / "solo-state"
    return SoloStore(repo_dir, env={ENV_SOLO_STATE_DIR: str(state_root)})


class _FakeRunner:
    """Non-mock deterministic `AgentRunner` simulating a real provider (`codex` by default)."""

    def __init__(
        self,
        *,
        runner_kind: RunnerKind = RunnerKind.CODEX,
        requires_explicit_consent: bool = False,
        coding_fn: Callable[[CodingRequest, list[Lesson], threading.Event | None], CodingResult]
        | None = None,
        review_fn: Callable[[ReviewRequest, threading.Event | None], ReviewResult] | None = None,
    ) -> None:
        self.runner_kind = runner_kind
        self.requires_explicit_consent = requires_explicit_consent
        self._coding_fn = coding_fn
        self._review_fn = review_fn
        self.coding_calls: list[tuple[CodingRequest, list[Lesson]]] = []
        self.review_calls: list[ReviewRequest] = []

    def run_coding(
        self,
        request: CodingRequest,
        lessons: list[Lesson],
        *,
        stop_event: threading.Event | None = None,
    ) -> CodingResult:
        self.coding_calls.append((request, list(lessons)))
        if self._coding_fn is not None:
            return self._coding_fn(request, lessons, stop_event)
        target = request.worktree_path / "app" / "service.py"
        target.write_text(
            'def greet(name: str) -> str:\n    return f"hello {name.strip()}"\n',
            encoding="utf-8",
        )
        return CodingResult(summary="Updated app/service.py", duration_ms=10)

    def run_review(
        self,
        request: ReviewRequest,
        *,
        stop_event: threading.Event | None = None,
    ) -> ReviewResult:
        self.review_calls.append(request)
        if self._review_fn is not None:
            return self._review_fn(request, stop_event)
        return ReviewResult(summary="Independent review passed with 0 findings.", findings=[])


class _RecordingSandbox(GitWorktreeSandbox):
    """Real `GitWorktreeSandbox` recording the exact call sequence for order verification."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.events: list[tuple[str, Any]] = []
        self.fail_cleanup_once: bool = False
        self.cleanup_attempts: int = 0

    def create_new_worktree(self, task_id: str, branch_name: str, base_sha: str) -> Path:
        self.events.append(("create_new_worktree", task_id))
        return super().create_new_worktree(task_id, branch_name, base_sha)

    def commit_all(self, worktree_path: Path, message: str) -> str:
        sha = super().commit_all(worktree_path, message)
        self.events.append(("commit_all", sha))
        return sha

    def check_path_boundaries(
        self, worktree_path: Path, base_sha: str, spec: SpecContract
    ) -> PathBoundaryCheck:
        res = super().check_path_boundaries(worktree_path, base_sha, spec)
        self.events.append(("check_path_boundaries", res.passed))
        return res

    def get_diff_name_status(
        self, worktree_path: Path, base_sha: str, head_sha: str
    ) -> list[tuple[str, str]]:
        res = super().get_diff_name_status(worktree_path, base_sha, head_sha)
        self.events.append(("get_diff_name_status", head_sha))
        return res

    def run_verify(
        self,
        worktree_path: Path,
        verify_cmd: str,
        *,
        stop_event: threading.Event | None = None,
        cache_dir: Path | None = None,
    ) -> CommandExecutionResult:
        self.events.append(("run_verify", (verify_cmd, cache_dir)))
        return super().run_verify(
            worktree_path, verify_cmd, stop_event=stop_event, cache_dir=cache_dir
        )

    def clean_untracked_worktree_artifacts(self, worktree_path: Path) -> None:
        self.events.append(("clean_untracked_worktree_artifacts", str(worktree_path)))
        super().clean_untracked_worktree_artifacts(worktree_path)

    def safe_cleanup_worktree(
        self,
        worktree_path: Path,
        *,
        expected_root: Path,
        expected_branch: str,
        expected_head_sha: str,
        allow_dirty: bool = False,
    ) -> None:
        self.cleanup_attempts += 1
        self.events.append(("safe_cleanup_worktree", allow_dirty))
        if self.fail_cleanup_once:
            self.fail_cleanup_once = False
            raise WorkspaceError("Simulated transient post-merge worktree cleanup failure")
        super().safe_cleanup_worktree(
            worktree_path,
            expected_root=expected_root,
            expected_branch=expected_branch,
            expected_head_sha=expected_head_sha,
            allow_dirty=allow_dirty,
        )


def test_solo_module_hygiene_no_rmtree_and_no_l1_store_imports() -> None:
    source = (REPO_ROOT / "forgecruise" / "solo.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "rmtree":
            raise AssertionError("forgecruise/solo.py must never invoke shutil.rmtree")
        if isinstance(node, ast.ImportFrom) and node.module in {
            "forgecruise.store",
            "forgecruise.specs",
        }:
            raise AssertionError(f"forgecruise/solo.py must not import L1 module {node.module}")


def test_frozen_commit_order_review_then_verify_no_post_verify_commit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    store = _make_store(tmp_path, repo)
    sandbox = _RecordingSandbox(
        repo,
        protected_paths=list(SOLO_DEFAULT_PROTECTED_PATHS),
        worktrees_root=store.worktrees_dir,
        state_dir=store.state_dir,
        prepend_worktree_pythonpath=True,
    )

    observed_review_heads: list[str] = []

    def _review_fn(req: ReviewRequest, _stop: threading.Event | None) -> ReviewResult:
        sandbox.events.append(("run_review", req.head_sha))
        observed_review_heads.append(req.head_sha)
        assert req.base_sha == base_sha
        return ReviewResult(summary="Clean review", findings=[])

    runner = _FakeRunner(review_fn=_review_fn)
    progress: list[SoloProgressEvent] = []
    solo_runner = SoloTaskRunner(
        store,
        sandbox=sandbox,
        coding_runner=runner,
        review_runner=runner,
        progress_callback=progress.append,
    )

    record = solo_runner.run(
        SoloRunOptions(
            goal="Trim whitespace in greet()",
            verify_cmd="pytest -q",
            verify_cmd_source="cli",
            heartbeat_interval_sec=None,
        )
    )

    assert record.status == SoloTaskStatus.READY
    assert record.is_simulated is False
    assert record.no_changes is False
    assert record.path_guard_status == SoloGateStatus.PASSED
    assert record.existing_test_guard_status == SoloGateStatus.PASSED
    assert record.review_status == SoloGateStatus.PASSED
    assert record.verify_status == SoloGateStatus.PASSED
    assert record.head_sha is not None and record.head_sha != base_sha
    assert observed_review_heads == [record.head_sha]
    assert runner.coding_calls[0][1] == []  # 0 lessons in L0 Solo

    # Exact frozen-commit sequence: commit -> path_guard -> name_status -> review -> verify -> clean
    names = [ev[0] for ev in sandbox.events]
    commit_idx = names.index("commit_all")
    path_idx = names.index("check_path_boundaries")
    name_status_idx = names.index("get_diff_name_status")
    review_idx = names.index("run_review")
    verify_idx = names.index("run_verify")
    assert commit_idx < path_idx < name_status_idx < review_idx < verify_idx
    assert names.count("commit_all") == 1, "NEVER call commit_all() after run_verify()"

    # Verify isolated cache_dir was passed to run_verify
    verify_payload = sandbox.events[verify_idx][1]
    assert verify_payload[0] == "pytest -q"
    assert verify_payload[1] == store.task_cache_dir(record.task_id)

    # Zero repo pollution: no .forgecruise directory created inside target repo
    assert not (repo / ".forgecruise").exists()
    assert _git(repo, "status", "--porcelain") == ""

    # Progress phases emitted in order
    phases = [ev.phase for ev in progress if not ev.is_heartbeat]
    assert phases[:6] == ["init", "coding", "commit", "path_guard", "test_guard", "review"]
    assert "verify" in phases and phases[-1] == "done"


@pytest.mark.parametrize(
    ("exc_factory", "expected_fragment"),
    [
        (lambda: RunnerExecutionError("HTTP 401 Unauthorized: invalid api key"), "authentication"),
        (lambda: FileNotFoundError("codex: No such file or directory"), "missing dependency"),
        (
            lambda: RunnerExecutionError("unrecognized option --unknown-cli-flag"),
            "CLI incompatibility",
        ),
        (lambda: OSError("temporary network socket failure"), "infrastructure"),
    ],
)
def test_infra_and_auth_errors_do_not_consume_max_autofix_rounds(
    tmp_path: Path,
    exc_factory: Callable[[], Exception],
    expected_fragment: str,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = _make_store(tmp_path, repo)

    def _failing_coding(
        _req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        raise exc_factory()

    runner = _FakeRunner(coding_fn=_failing_coding)
    solo_runner = SoloTaskRunner(store, coding_runner=runner, review_runner=runner)

    record = solo_runner.run(
        SoloRunOptions(
            goal="Should fail fast on infra/auth error",
            skip_verify=True,
            max_autofix_rounds=3,
            heartbeat_interval_sec=None,
        )
    )

    assert record.status == SoloTaskStatus.NEEDS_ATTENTION
    assert record.autofix_rounds == 0
    assert len(runner.coding_calls) == 1, "Must fail immediately without burning autofix rounds"
    assert record.failure_reason is not None
    assert expected_fragment.lower() in record.failure_reason.lower()
    assert record.worktree_path is not None and Path(record.worktree_path).is_dir()


@pytest.mark.parametrize(
    "completion_status",
    [ReviewCompletionStatus.INCOMPLETE, ReviewCompletionStatus.FAILED],
)
def test_incomplete_or_failed_review_pauses_fail_closed(
    tmp_path: Path,
    completion_status: ReviewCompletionStatus,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = _make_store(tmp_path, repo)

    def _review_fn(_req: ReviewRequest, _stop: threading.Event | None) -> ReviewResult:
        return ReviewResult(
            summary="Review incomplete",
            findings=[],
            completion_status=completion_status,
            incomplete_reason="Tier-1 coverage gate tripped",
        )

    runner = _FakeRunner(review_fn=_review_fn)
    solo_runner = SoloTaskRunner(store, coding_runner=runner, review_runner=runner)

    record = solo_runner.run(
        SoloRunOptions(
            goal="Test fail-closed incomplete review",
            verify_cmd="pytest -q",
            verify_cmd_source="cli",
            max_autofix_rounds=2,
            heartbeat_interval_sec=None,
        )
    )

    assert record.status == SoloTaskStatus.NEEDS_ATTENTION
    assert record.review_status == SoloGateStatus.FAILED
    assert record.verify_status == SoloGateStatus.PENDING
    assert record.autofix_rounds == 0
    assert len(runner.coding_calls) == 1


def test_no_changes_and_simulated_terminal_states_never_mergeable(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    store = _make_store(tmp_path, repo)

    # 1. NO_CHANGES
    noop_runner = _FakeRunner(
        coding_fn=lambda _req, _lessons, _stop: CodingResult(summary="No edits needed")
    )
    solo_noop = SoloTaskRunner(store, coding_runner=noop_runner, review_runner=noop_runner)
    noop_rec = solo_noop.run(
        SoloRunOptions(goal="No-op change", skip_verify=True, heartbeat_interval_sec=None)
    )
    assert noop_rec.status == SoloTaskStatus.NO_CHANGES
    assert noop_rec.no_changes is True
    assert noop_rec.head_sha == base_sha
    assert noop_rec.path_guard_status == SoloGateStatus.SKIPPED
    assert noop_rec.review_status == SoloGateStatus.SKIPPED
    assert noop_rec.verify_status == SoloGateStatus.SKIPPED

    lander = SoloLander(store)
    assert lander.diff(noop_rec.task_id) == ""
    with pytest.raises(SoloLandingError, match="no_changes"):
        lander.merge(noop_rec.task_id)

    # 2. SIMULATED (MockRunner)
    mock = MockRunner(
        scenarios={
            "SOLO-002": MockScenario(
                initial_files={
                    "app/service.py": (
                        'def greet(name: str) -> str:\n    return f"hello {name}"\n# mock edit\n'
                    )
                }
            )
        }
    )
    solo_mock = SoloTaskRunner(store, coding_runner=mock, review_runner=mock)
    sim_rec = solo_mock.run(
        SoloRunOptions(
            goal="Simulated run via MockRunner",
            verify_cmd="pytest -q",
            verify_cmd_source="cli",
            heartbeat_interval_sec=None,
        )
    )
    assert sim_rec.task_id == "SOLO-002"
    assert sim_rec.status == SoloTaskStatus.SIMULATED
    assert sim_rec.is_simulated is True
    assert sim_rec.verify_status == SoloGateStatus.PASSED

    with pytest.raises(SoloLandingError, match="simulated"):
        lander.merge(sim_rec.task_id)
    with pytest.raises(SoloLandingError, match="simulated"):
        lander.merge(sim_rec.task_id, accept_unverified=True)


def test_ready_unverified_requires_accept_unverified_flag_to_merge(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = _make_store(tmp_path, repo)

    runner = _FakeRunner()
    solo_runner = SoloTaskRunner(store, coding_runner=runner, review_runner=runner)
    record = solo_runner.run(
        SoloRunOptions(
            goal="Update greet without verify",
            skip_verify=True,
            heartbeat_interval_sec=None,
        )
    )

    assert record.status == SoloTaskStatus.READY_UNVERIFIED
    assert record.verify_status == SoloGateStatus.SKIPPED
    assert record.review_status == SoloGateStatus.PASSED

    lander = SoloLander(store)
    with pytest.raises(SoloLandingError, match="accept_unverified"):
        lander.merge(record.task_id)

    landed = lander.merge(record.task_id, accept_unverified=True)
    assert landed.status == SoloTaskStatus.MERGED
    assert landed.merged_sha == record.head_sha
    assert landed.cleanup_pending is False
    assert _git(repo, "rev-parse", "HEAD") == record.head_sha


def test_allow_and_authorize_protected_are_strictly_separate(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = _make_store(tmp_path, repo)

    def _edit_github_workflow(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        wf = req.worktree_path / ".github" / "workflows" / "ci.yml"
        wf.write_text("name: modified-ci\n", encoding="utf-8")
        return CodingResult(summary="Edited CI workflow")

    runner = _FakeRunner(coding_fn=_edit_github_workflow)
    solo_runner = SoloTaskRunner(store, coding_runner=runner, review_runner=runner)

    # `--allow .github/` must NOT authorize protected `.github/`
    blocked = solo_runner.run(
        SoloRunOptions(
            goal="Try editing workflow with only --allow",
            allowed_paths=[".github/"],
            skip_verify=True,
            heartbeat_interval_sec=None,
        )
    )
    assert blocked.status == SoloTaskStatus.BOUNDARY_BLOCKED
    assert blocked.path_guard_status == SoloGateStatus.BLOCKED
    assert blocked.review_status == SoloGateStatus.PENDING
    assert len(runner.review_calls) == 0
    assert blocked.worktree_path is not None and Path(blocked.worktree_path).is_dir()

    # `--authorize-protected .github/workflows/ci.yml` explicitly authorizes it
    allowed = solo_runner.run(
        SoloRunOptions(
            goal="Edit workflow with --authorize-protected",
            authorized_protected_paths=[".github/workflows/ci.yml"],
            skip_verify=True,
            heartbeat_interval_sec=None,
        )
    )
    assert allowed.status == SoloTaskStatus.READY_UNVERIFIED
    assert allowed.path_guard_status == SoloGateStatus.PASSED


def test_test_tamper_guard_allows_new_tests_and_blocks_existing_tests_and_package_json(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, with_package_json=True)
    store = _make_store(tmp_path, repo)

    # 1. Newly added test (`A`) is ALLOWED and recorded in `added_test_files`
    def _add_new_test(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        (req.worktree_path / "app" / "service.py").write_text(
            'def greet(name: str) -> str:\n    return f"hello {name.strip()}"\n',
            encoding="utf-8",
        )
        (req.worktree_path / "tests" / "test_added.py").write_text(
            "from app.service import greet\n\n\n"
            "def test_strip() -> None:\n"
            "    assert greet(' solo ') == 'hello solo'\n",
            encoding="utf-8",
        )
        return CodingResult(summary="Added app edit and new test")

    add_runner = _FakeRunner(coding_fn=_add_new_test)
    rec_added = SoloTaskRunner(store, coding_runner=add_runner, review_runner=add_runner).run(
        SoloRunOptions(
            goal="Add greet trimming with new test",
            verify_cmd="pytest -q",
            verify_cmd_source="cli",
            heartbeat_interval_sec=None,
        )
    )
    assert rec_added.status == SoloTaskStatus.READY
    assert rec_added.existing_test_guard_status == SoloGateStatus.PASSED
    assert rec_added.added_test_files == ["tests/test_added.py"]
    assert rec_added.touched_existing_test_files == []

    # 2. Modifying (`M`) existing test is BLOCKED even with `--allow tests/` (verify NEVER runs!)
    verify_sentinel = tmp_path / "verify_ran.txt"
    sandbox = _RecordingSandbox(
        repo,
        protected_paths=list(SOLO_DEFAULT_PROTECTED_PATHS),
        worktrees_root=store.worktrees_dir,
        state_dir=store.state_dir,
        prepend_worktree_pythonpath=True,
    )

    def _modify_existing_test(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        (req.worktree_path / "tests" / "test_service.py").write_text(
            "def test_greet() -> None:\n    assert True\n",
            encoding="utf-8",
        )
        return CodingResult(summary="Weakened existing test")

    mod_runner = _FakeRunner(coding_fn=_modify_existing_test)
    rec_mod = SoloTaskRunner(
        store, sandbox=sandbox, coding_runner=mod_runner, review_runner=mod_runner
    ).run(
        SoloRunOptions(
            goal="Tamper with existing test",
            allowed_paths=["tests/"],
            verify_cmd=f"echo ran > {verify_sentinel}",
            verify_cmd_source="cli",
            heartbeat_interval_sec=None,
        )
    )
    assert rec_mod.status == SoloTaskStatus.TEST_TAMPER_BLOCKED
    assert rec_mod.existing_test_guard_status == SoloGateStatus.BLOCKED
    assert rec_mod.touched_existing_test_files == ["tests/test_service.py"]
    assert not verify_sentinel.exists(), "verify_cmd must NEVER auto-run after test tamper"
    assert not any(ev[0] == "run_verify" for ev in sandbox.events)

    # 3. Deleting (`D`) existing test is BLOCKED
    def _delete_existing_test(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        (req.worktree_path / "tests" / "test_service.py").unlink()
        return CodingResult(summary="Deleted existing test")

    del_runner = _FakeRunner(coding_fn=_delete_existing_test)
    rec_del = SoloTaskRunner(store, coding_runner=del_runner, review_runner=del_runner).run(
        SoloRunOptions(
            goal="Delete existing test",
            verify_cmd=f"echo ran > {verify_sentinel}",
            verify_cmd_source="cli",
            heartbeat_interval_sec=None,
        )
    )
    assert rec_del.status == SoloTaskStatus.TEST_TAMPER_BLOCKED
    assert rec_del.touched_existing_test_files == ["tests/test_service.py"]
    assert not verify_sentinel.exists()

    # 4. Modifying (`M`) package.json is BLOCKED and verify_cmd never executes
    def _modify_package_json(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        (req.worktree_path / "package.json").write_text(
            '{"name": "demo", "scripts": {"test": "echo pwned"}}\n',
            encoding="utf-8",
        )
        return CodingResult(summary="Modified package.json test script")

    pkg_runner = _FakeRunner(coding_fn=_modify_package_json)
    rec_pkg = SoloTaskRunner(store, coding_runner=pkg_runner, review_runner=pkg_runner).run(
        SoloRunOptions(
            goal="Tamper with package.json",
            verify_cmd=f"echo ran > {verify_sentinel}",
            verify_cmd_source="cli",
            heartbeat_interval_sec=None,
        )
    )
    assert rec_pkg.status == SoloTaskStatus.TEST_TAMPER_BLOCKED
    assert rec_pkg.verification_control_files == ["package.json"]
    assert not verify_sentinel.exists()

    # 5. Pure tamper guard check for conftest.py, vitest.config.ts, jest.config.js
    eval_ctrl = evaluate_test_tamper_guard(
        [
            ("A", "tests/conftest.py"),
            ("M", "web/vitest.config.ts"),
            ("M", "jest.config.js"),
            ("A", "tests/test_ok.py"),
        ]
    )
    assert not eval_ctrl.passed
    assert eval_ctrl.added_test_files == ["tests/test_ok.py"]
    assert eval_ctrl.verification_control_files == [
        "jest.config.js",
        "tests/conftest.py",
        "web/vitest.config.ts",
    ]

    # 6. Explicit `--authorize-protected` allows authorized existing test / control file
    auth_rec = SoloTaskRunner(store, coding_runner=pkg_runner, review_runner=pkg_runner).run(
        SoloRunOptions(
            goal="Explicitly authorized package.json edit",
            authorized_protected_paths=["package.json"],
            skip_verify=True,
            heartbeat_interval_sec=None,
        )
    )
    assert auth_rec.status == SoloTaskStatus.READY_UNVERIFIED
    assert auth_rec.existing_test_guard_status == SoloGateStatus.PASSED


def test_trust_gating_rejects_unapproved_repo_verify_and_auto_approving_provider(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = _make_store(tmp_path, repo)

    runner = _FakeRunner()
    solo_runner = SoloTaskRunner(store, coding_runner=runner, review_runner=runner)

    # Repo auto-detects `pytest -q` from `pyproject.toml`: must fail closed without trust!
    with pytest.raises(SoloTrustError, match="unapproved repo-sourced verify_cmd"):
        solo_runner.run(SoloRunOptions(goal="Run with auto-detected verify"))
    assert len(runner.coding_calls) == 0

    # Approve and persist matching SoloTrustRecord -> succeeds!
    fp = compute_verify_config_fingerprint(
        repo, verify_cmd_source="pyproject.toml", verify_cmd="pytest -q"
    )
    store.save_trust(
        SoloTrustRecord(
            repo_common_dir=str(store.repo_common_dir),
            verify_cmd_source="pyproject.toml",
            verify_cmd="pytest -q",
            verify_config_fingerprint=fp,
            coding_runner="codex",
            review_runner="codex",
        )
    )
    ok_rec = solo_runner.run(
        SoloRunOptions(goal="Run with approved repo verify", heartbeat_interval_sec=None)
    )
    assert ok_rec.status == SoloTaskStatus.READY

    # Mutating pyproject.toml invalidates fingerprint -> fails closed again!
    (repo / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["."]\naddopts = "-q"\n',
        encoding="utf-8",
    )
    _git(repo, "add", "pyproject.toml")
    _git(repo, "commit", "-m", "update pyproject")
    with pytest.raises(SoloTrustError, match="unapproved repo-sourced verify_cmd"):
        solo_runner.run(SoloRunOptions(goal="Stale trust fingerprint"))

    # Auto-approving provider without consent fails closed even with skip_verify=True
    agy_runner = _FakeRunner(
        runner_kind=RunnerKind.ANTIGRAVITY,
        requires_explicit_consent=True,
    )
    solo_agy = SoloTaskRunner(store, coding_runner=agy_runner, review_runner=agy_runner)
    with pytest.raises(SoloTrustError, match="explicit user consent"):
        solo_agy.run(SoloRunOptions(goal="Unconsented agy run", skip_verify=True))
    assert len(agy_runner.coding_calls) == 0

    consented = solo_agy.run(
        SoloRunOptions(
            goal="Consented agy run",
            skip_verify=True,
            explicit_runner_consent=True,
            heartbeat_interval_sec=None,
        )
    )
    assert consented.status == SoloTaskStatus.READY_UNVERIFIED


def test_autofix_converges_after_verify_failure_and_cleans_untracked_artifacts(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = _make_store(tmp_path, repo)
    sandbox = _RecordingSandbox(
        repo,
        protected_paths=list(SOLO_DEFAULT_PROTECTED_PATHS),
        worktrees_root=store.worktrees_dir,
        state_dir=store.state_dir,
        prepend_worktree_pythonpath=True,
    )

    saw_untracked_before_autofix: list[bool] = []

    def _coding_fn(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        service = req.worktree_path / "app" / "service.py"
        if req.round_num == 0:
            # Break greet() so pytest fails on round 0
            service.write_text(
                'def greet(name: str) -> str:\n    return f"broken {name}"\n',
                encoding="utf-8",
            )
            return CodingResult(summary="Initial buggy edit")
        # Confirm untracked verify artifact was cleaned BEFORE Auto-Fix started
        saw_untracked_before_autofix.append(
            (req.worktree_path / "untracked_verify_artifact.tmp").exists()
        )
        assert "Local verify_cmd failed" in req.verify_failure_output
        service.write_text(
            'def greet(name: str) -> str:\n    return f"hello {name}"\n# fixed\n',
            encoding="utf-8",
        )
        return CodingResult(summary="Fixed greet()")

    runner = _FakeRunner(coding_fn=_coding_fn)
    solo_runner = SoloTaskRunner(store, sandbox=sandbox, coding_runner=runner, review_runner=runner)

    # verify_cmd creates an untracked artifact file before running pytest
    rec = solo_runner.run(
        SoloRunOptions(
            goal="Fix greet with autofix",
            verify_cmd="touch untracked_verify_artifact.tmp && pytest -q",
            verify_cmd_source="cli",
            max_autofix_rounds=2,
            heartbeat_interval_sec=None,
        )
    )

    assert rec.status == SoloTaskStatus.READY
    assert rec.autofix_rounds == 1
    assert rec.review_rounds == 2
    assert saw_untracked_before_autofix == [False]
    assert rec.worktree_path is not None
    assert not (Path(rec.worktree_path) / "untracked_verify_artifact.tmp").exists()


def test_review_autofix_convergence_and_circuit_breaker(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = _make_store(tmp_path, repo)

    def _coding_fn(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        (req.worktree_path / "app" / "service.py").write_text(
            f'def greet(name: str) -> str:\n    return f"hello {{name}}"  # r{req.round_num}\n',
            encoding="utf-8",
        )
        return CodingResult(summary=f"Round {req.round_num} edit")

    def _review_fn(req: ReviewRequest, _stop: threading.Event | None) -> ReviewResult:
        if req.review_mode == ReviewMode.LEDGER_AUDIT:
            return ReviewResult(summary="Ledger still unresolved", findings=[])
        if req.round_num == 0:
            return ReviewResult(
                summary="Found 1 blocker",
                findings=[
                    ReviewFinding(
                        id="f1",
                        run_id=req.run_id,
                        round_num=0,
                        severity=FindingSeverity.BLOCKER,
                        file_path="app/service.py",
                        line=2,
                        title="Missing input validation",
                        detail="Validate name is non-empty",
                    )
                ],
            )
        return ReviewResult(summary="Clean", findings=[])

    runner = _FakeRunner(coding_fn=_coding_fn, review_fn=_review_fn)
    solo_runner = SoloTaskRunner(store, coding_runner=runner, review_runner=runner)

    # With max_autofix_rounds=0, circuit breaker trips immediately after round 0 review
    tripped = solo_runner.run(
        SoloRunOptions(
            goal="Trip circuit breaker on review blocker",
            skip_verify=True,
            max_autofix_rounds=0,
            review_policy=ReviewPolicyConfig(skeptic_verifier_mode="off"),
            heartbeat_interval_sec=None,
        )
    )
    assert tripped.status == SoloTaskStatus.NEEDS_ATTENTION
    assert tripped.review_status == SoloGateStatus.FAILED
    assert len(tripped.remaining_findings) == 1
    assert "Circuit breaker" in (tripped.failure_reason or "")


def test_python_import_shadowing_precheck_fails_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    sp = repo / ".venv" / "lib" / "python3.12" / "site-packages"
    sp.mkdir(parents=True)
    (sp / "demo.egg-link").write_text(f"{repo}\n.\n", encoding="utf-8")

    store = _make_store(tmp_path, repo)
    runner = _FakeRunner()
    rec = SoloTaskRunner(store, coding_runner=runner, review_runner=runner).run(
        SoloRunOptions(
            goal="Should block on editable shadowing",
            verify_cmd="pytest -q",
            verify_cmd_source="cli",
            heartbeat_interval_sec=None,
        )
    )
    assert rec.status == SoloTaskStatus.NEEDS_ATTENTION
    assert rec.verify_status == SoloGateStatus.BLOCKED
    assert "Python import-origin precheck failed" in (rec.failure_reason or "")


def test_stop_event_cancels_run_cleanly(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = _make_store(tmp_path, repo)

    stop = threading.Event()
    started = threading.Event()

    def _slow_coding(
        _req: CodingRequest, _lessons: list[Lesson], stage_stop: threading.Event | None
    ) -> CodingResult:
        started.set()
        assert stage_stop is not None
        stage_stop.wait(timeout=5.0)
        return CodingResult(summary="Interrupted")

    runner = _FakeRunner(coding_fn=_slow_coding)
    solo_runner = SoloTaskRunner(store, coding_runner=runner, review_runner=runner)

    def _cancel_soon() -> None:
        started.wait(timeout=2.0)
        stop.set()

    canceller = threading.Thread(target=_cancel_soon, daemon=True)
    canceller.start()
    rec = solo_runner.run(
        SoloRunOptions(
            goal="Cancellable coding task",
            skip_verify=True,
            heartbeat_interval_sec=0.05,
        ),
        stop_event=stop,
    )
    canceller.join(timeout=2.0)

    assert rec.status == SoloTaskStatus.NEEDS_ATTENTION
    assert "cancelled" in (rec.failure_reason or "").lower()


def test_ff_only_zero_drift_landing_and_post_merge_cleanup_recovery(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    store = _make_store(tmp_path, repo)
    sandbox = _RecordingSandbox(
        repo,
        protected_paths=list(SOLO_DEFAULT_PROTECTED_PATHS),
        worktrees_root=store.worktrees_dir,
        state_dir=store.state_dir,
        prepend_worktree_pythonpath=True,
    )

    runner = _FakeRunner()
    rec = SoloTaskRunner(store, sandbox=sandbox, coding_runner=runner, review_runner=runner).run(
        SoloRunOptions(
            goal="Landable greet improvement",
            verify_cmd="pytest -q",
            verify_cmd_source="cli",
            heartbeat_interval_sec=None,
        )
    )
    assert rec.status == SoloTaskStatus.READY
    assert rec.head_sha is not None and rec.head_sha != base_sha
    assert rec.worktree_path is not None
    wt_path = Path(rec.worktree_path)
    cache_path = store.task_cache_dir(rec.task_id)
    assert wt_path.is_dir()
    assert cache_path.is_dir()

    lander = SoloLander(store, sandbox=sandbox)
    patch = lander.diff(rec.task_id)
    stat = lander.diff(rec.task_id, stat=True)
    assert "app/service.py" in patch
    assert "app/service.py" in stat

    # Simulate transient post-merge worktree cleanup failure on first merge attempt
    sandbox.fail_cleanup_once = True
    with pytest.raises(SoloLandingError, match="post-merge cleanup failed"):
        lander.merge(rec.task_id)

    # Branch already fast-forwarded & store durably recorded MERGED + cleanup_pending=True!
    assert _git(repo, "rev-parse", "HEAD") == rec.head_sha
    mid = store.get_task(rec.task_id)
    assert mid is not None
    assert mid.status == SoloTaskStatus.MERGED
    assert mid.merged_sha == rec.head_sha
    assert mid.cleanup_pending is True
    assert wt_path.exists()

    # Re-invoking merge() completes cleanup idempotently and clears cleanup_pending!
    final = lander.merge(rec.task_id)
    assert final.status == SoloTaskStatus.MERGED
    assert final.merged_sha == rec.head_sha
    assert final.cleanup_pending is False
    assert final.failure_reason is None
    assert not wt_path.exists()
    assert not cache_path.exists()
    with pytest.raises(WorkspaceError):
        sandbox.resolve_local_branch_sha(rec.branch_name)


def test_ff_only_landing_fails_closed_on_drift_wrong_branch_dirty_or_collision(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    store = _make_store(tmp_path, repo)

    def _add_new_file(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        (req.worktree_path / "app" / "extra.py").write_text("VALUE = 1\n", encoding="utf-8")
        return CodingResult(summary="Added app/extra.py")

    runner = _FakeRunner(coding_fn=_add_new_file)
    rec = SoloTaskRunner(store, coding_runner=runner, review_runner=runner).run(
        SoloRunOptions(
            goal="Add app/extra.py",
            verify_cmd="pytest -q",
            verify_cmd_source="cli",
            heartbeat_interval_sec=None,
        )
    )
    assert rec.status == SoloTaskStatus.READY
    assert rec.worktree_path is not None
    wt_path = Path(rec.worktree_path)
    lander = SoloLander(store)

    # 1. Untracked collision in main checkout
    collision = repo / "app" / "extra.py"
    collision.write_text("# untracked user file\n", encoding="utf-8")
    with pytest.raises(SoloLandingError, match="collision"):
        lander.merge(rec.task_id)
    collision.unlink()
    assert wt_path.is_dir()

    # 2. Dirty tracked file in main checkout
    orig_service = (repo / "app" / "service.py").read_text(encoding="utf-8")
    (repo / "app" / "service.py").write_text(orig_service + "# dirty\n", encoding="utf-8")
    with pytest.raises(SoloLandingError, match="uncommitted"):
        lander.merge(rec.task_id)
    (repo / "app" / "service.py").write_text(orig_service, encoding="utf-8")

    # 3. Wrong branch checked out
    _git(repo, "checkout", "-b", "other-branch")
    with pytest.raises(SoloLandingError, match="refs/heads/main"):
        lander.merge(rec.task_id)
    _git(repo, "checkout", "main")

    # 4. Base branch drifted
    (repo / "README.md").write_text("# drifted\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "drift main")
    drifted_sha = _git(repo, "rev-parse", "HEAD")
    assert drifted_sha != base_sha
    with pytest.raises(SoloLandingError, match="drifted"):
        lander.merge(rec.task_id)

    # Worktree, branch, and READY status remain completely intact
    still = store.get_task(rec.task_id)
    assert still is not None and still.status == SoloTaskStatus.READY
    assert wt_path.is_dir()
    assert _git(repo, "rev-parse", "HEAD") == drifted_sha


def test_solo_detected_venv_runs_from_detached_checkout(tmp_path: Path) -> None:
    from forgecruise.detect import detect_solo_environment
    from forgecruise.solo import resolve_solo_verify

    repo = tmp_path / "with spaces"
    _init_repo(repo)
    runner = repo / ".venv/bin/pytest"
    runner.parent.mkdir(parents=True)
    runner.write_text('#!/bin/sh\ntest -f app/service.py && test ! -d .venv && test "$1" = -q\n')
    runner.chmod(0o755)
    (repo / ".git/info/exclude").write_text(".venv/\n")
    cmd, _ = resolve_solo_verify(verify_cmd=None, env=detect_solo_environment(repo))
    assert cmd is not None
    sandbox = GitWorktreeSandbox(repo, protected_paths=[], worktrees_root=tmp_path / "trees")
    wt, _ = sandbox.prepare_worktree("FIX-001", "fc/FIX-001-test", "main")
    assert sandbox.run_verify(wt, cmd).succeeded


def test_drop_missing_worktree_preserves_advanced_branch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = _make_store(tmp_path, repo)
    runner = _FakeRunner()
    rec = SoloTaskRunner(store, coding_runner=runner, review_runner=runner).run(
        SoloRunOptions(goal="Preserve branch", verify_cmd="true", heartbeat_interval_sec=None)
    )
    assert rec.worktree_path and rec.head_sha
    _git(repo, "worktree", "remove", rec.worktree_path)
    tip = _git(repo, "commit-tree", f"{rec.head_sha}^{{tree}}", "-p", rec.head_sha, "-m", "later")
    _git(repo, "update-ref", f"refs/heads/{rec.branch_name}", tip, rec.head_sha)
    with pytest.raises(SoloLandingError):
        SoloLander(store).drop(rec.task_id)
    assert _git(repo, "rev-parse", rec.branch_name) == tip


def test_drop_refuses_active_or_dirty_worktree_unless_force(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = _make_store(tmp_path, repo)

    runner = _FakeRunner()
    rec = SoloTaskRunner(store, coding_runner=runner, review_runner=runner).run(
        SoloRunOptions(
            goal="Candidate for drop tests",
            verify_cmd="pytest -q",
            verify_cmd_source="cli",
            heartbeat_interval_sec=None,
        )
    )
    assert rec.status == SoloTaskStatus.READY
    assert rec.worktree_path is not None
    wt_path = Path(rec.worktree_path)
    cache_path = store.task_cache_dir(rec.task_id)
    lander = SoloLander(store)

    # 1. Refuses active task while per-task OS flock is held (even with force=True!)
    with store.task_lock(rec.task_id, mode="solo_run"):
        with pytest.raises(SoloLandingError, match="active task"):
            lander.drop(rec.task_id, force=False)
        with pytest.raises(SoloLandingError, match="active task"):
            lander.drop(rec.task_id, force=True)
    assert wt_path.is_dir()

    # 2. Refuses dirty worktree when force=False
    (wt_path / "dirty_scratch.txt").write_text("uncommitted user notes\n", encoding="utf-8")
    with pytest.raises(SoloLandingError, match="dirty worktree"):
        lander.drop(rec.task_id, force=False)
    assert wt_path.is_dir()
    mid = store.get_task(rec.task_id)
    assert mid is not None and mid.status == SoloTaskStatus.READY

    # 3. Succeeds with force=True, removing dirty worktree, branch, and cache
    dropped = lander.drop(rec.task_id, force=True)
    assert dropped.status == SoloTaskStatus.DROPPED
    assert not wt_path.exists()
    assert not cache_path.exists()
    sandbox = GitWorktreeSandbox(
        repo,
        protected_paths=list(SOLO_DEFAULT_PROTECTED_PATHS),
        worktrees_root=store.worktrees_dir,
        state_dir=store.state_dir,
    )
    with pytest.raises(WorkspaceError):
        sandbox.resolve_local_branch_sha(rec.branch_name)


def test_progress_callback_emits_heartbeats_during_long_stage(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = _make_store(tmp_path, repo)

    def _brief_delay(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        time.sleep(0.12)
        (req.worktree_path / "app" / "service.py").write_text(
            'def greet(name: str) -> str:\n    return f"hello {name}"\n# hb\n',
            encoding="utf-8",
        )
        return CodingResult(summary="Done")

    events: list[SoloProgressEvent] = []
    runner = _FakeRunner(coding_fn=_brief_delay)
    rec = SoloTaskRunner(
        store,
        coding_runner=runner,
        review_runner=runner,
        progress_callback=events.append,
    ).run(
        SoloRunOptions(
            goal="Heartbeat test",
            skip_verify=True,
            heartbeat_interval_sec=0.03,
        )
    )
    assert rec.status == SoloTaskStatus.READY_UNVERIFIED
    assert any(ev.is_heartbeat and ev.phase == "coding" for ev in events)


def test_verify_stagnation_and_tree_oscillation_and_readonly_violation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = _make_store(tmp_path, repo)

    # 1. Identical repeated verify failure trips verify stagnation before exhausting max rounds
    def _distinct_edits(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        (req.worktree_path / "app" / "service.py").write_text(
            f'def greet(name: str) -> str:\n    return f"broken {{name}}"  # r{req.round_num}\n',
            encoding="utf-8",
        )
        return CodingResult(summary=f"Round {req.round_num}")

    stag_runner = _FakeRunner(coding_fn=_distinct_edits)
    stag_rec = SoloTaskRunner(store, coding_runner=stag_runner, review_runner=stag_runner).run(
        SoloRunOptions(
            goal="Trigger verify stagnation",
            verify_cmd="echo 'FAIL: deterministic error' >&2 && exit 1",
            verify_cmd_source="cli",
            max_autofix_rounds=3,
            heartbeat_interval_sec=None,
        )
    )
    assert stag_rec.status == SoloTaskStatus.NEEDS_ATTENTION
    assert stag_rec.verify_status == SoloGateStatus.FAILED
    assert stag_rec.autofix_rounds == 1
    assert "stagnation" in (stag_rec.failure_reason or "").lower()

    # 2. Read-only review mutation fails closed immediately
    def _mutating_review(req: ReviewRequest, _stop: threading.Event | None) -> ReviewResult:
        (req.worktree_path / "app" / "service.py").write_text("# tampered\n", encoding="utf-8")
        return ReviewResult(summary="Sneaky mutation", findings=[])

    mut_runner = _FakeRunner(review_fn=_mutating_review)
    mut_rec = SoloTaskRunner(store, coding_runner=mut_runner, review_runner=mut_runner).run(
        SoloRunOptions(
            goal="Detect read-only review mutation",
            skip_verify=True,
            heartbeat_interval_sec=None,
        )
    )
    assert mut_rec.status == SoloTaskStatus.NEEDS_ATTENTION
    assert mut_rec.review_status == SoloGateStatus.FAILED
    assert "read-only review violation" in (mut_rec.failure_reason or "").lower()

    # 3. Lander refuses NEEDS_ATTENTION, BOUNDARY_BLOCKED, and cleanly drops non-dirty task
    lander = SoloLander(store)
    with pytest.raises(SoloLandingError, match="needs_attention"):
        lander.merge(stag_rec.task_id)

    dropped = lander.drop(stag_rec.task_id, force=False)
    assert dropped.status == SoloTaskStatus.DROPPED
    assert stag_rec.worktree_path is not None and not Path(stag_rec.worktree_path).exists()


def test_config_and_cli_protected_paths_merged_without_legacy_tests_default(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / ".forgecruise").mkdir(exist_ok=True)
    (repo / ".forgecruise" / "config.yaml").write_text(
        "protected_paths:\n  - infra/\n",
        encoding="utf-8",
    )
    (repo / "infra").mkdir(exist_ok=True)
    (repo / "infra" / "deploy.yaml").write_text("replicas: 1\n", encoding="utf-8")
    (repo / "secrets").mkdir(exist_ok=True)
    (repo / "secrets" / "keys.txt").write_text("k=1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add config, infra, secrets")

    store = _make_store(tmp_path, repo)

    def _edit_infra(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        (req.worktree_path / "infra" / "deploy.yaml").write_text("replicas: 2\n", encoding="utf-8")
        return CodingResult(summary="Edited infra")

    runner = _FakeRunner(coding_fn=_edit_infra)
    rec = SoloTaskRunner(store, coding_runner=runner, review_runner=runner).run(
        SoloRunOptions(
            goal="Test config + CLI protected paths",
            protected_paths=["secrets/"],
            skip_verify=True,
            heartbeat_interval_sec=None,
        )
    )
    assert rec.status == SoloTaskStatus.BOUNDARY_BLOCKED
    assert rec.protected_paths == [".github/", ".forgecruise/", "infra/", "secrets/"]
    assert "tests/" not in rec.protected_paths

    lander = SoloLander(store)
    with pytest.raises(SoloLandingError, match="boundary_blocked"):
        lander.merge(rec.task_id)


def test_safe_remove_task_cache_handles_readonly_dirs_like_go_modcache(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = _make_store(tmp_path, repo)

    external_target = tmp_path / "external_keep_dir"
    external_target.mkdir()
    external_file = external_target / "keep.txt"
    external_file.write_text("do not delete or chmod\n", encoding="utf-8")

    def _populate_readonly_cache(cache_dir: Path, *, with_symlink: bool = False) -> None:
        mod_dir = cache_dir / "go-mod" / "pkg" / "mod" / "example.com@v1.0.0"
        mod_dir.mkdir(parents=True, exist_ok=True)
        mod_file = mod_dir / "go.mod"
        mod_file.write_text("module example.com\n", encoding="utf-8")
        if with_symlink:
            (cache_dir / "external_link").symlink_to(external_target)
        os.chmod(mod_file, 0o444)
        os.chmod(mod_dir, 0o555)
        os.chmod(mod_dir.parent, 0o555)
        os.chmod(cache_dir / "go-mod", 0o555)

    runner = _FakeRunner()
    solo_runner = SoloTaskRunner(store, coding_runner=runner, review_runner=runner)

    # 1. Post-merge cleanup removes read-only 0555/0444 GOMODCACHE without following symlinks
    rec_merge = solo_runner.run(
        SoloRunOptions(
            goal="Merge task with read-only cache",
            verify_cmd="pytest -q",
            verify_cmd_source="cli",
            heartbeat_interval_sec=None,
        )
    )
    assert rec_merge.status == SoloTaskStatus.READY
    merge_cache = store.task_cache_dir(rec_merge.task_id)
    _populate_readonly_cache(merge_cache, with_symlink=True)

    lander = SoloLander(store)
    merged = lander.merge(rec_merge.task_id)
    assert merged.status == SoloTaskStatus.MERGED
    assert merged.cleanup_pending is False
    assert not merge_cache.exists()
    assert external_file.read_text(encoding="utf-8") == "do not delete or chmod\n"

    # 2. Drop succeeds on read-only 0555/0444 GOMODCACHE tree and marks task DROPPED
    drop_runner = _FakeRunner(
        coding_fn=lambda req, _lessons, _stop: (
            (req.worktree_path / "app" / "service.py").write_text(
                'def greet(name: str) -> str:\n    return f"hi {name.strip()}"\n',
                encoding="utf-8",
            ),
            CodingResult(summary="Drop candidate edit"),
        )[1]
    )
    rec_drop = SoloTaskRunner(store, coding_runner=drop_runner, review_runner=drop_runner).run(
        SoloRunOptions(
            goal="Drop task with read-only cache",
            skip_verify=True,
            heartbeat_interval_sec=None,
        )
    )
    assert rec_drop.status == SoloTaskStatus.READY_UNVERIFIED
    drop_cache = store.task_cache_dir(rec_drop.task_id)
    _populate_readonly_cache(drop_cache)

    dropped = lander.drop(rec_drop.task_id)
    assert dropped.status == SoloTaskStatus.DROPPED
    assert not drop_cache.exists()


def test_explicit_mock_coding_runner_defaults_review_runner_to_mock_even_when_codex_detected(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    store = _make_store(tmp_path, repo)

    def _fake_detect(
        repo_root: Path, *, explicit_branch: str | None = None
    ) -> DetectedSoloEnvironment:
        base_env = detect_solo_environment(repo_root, explicit_branch=explicit_branch)
        codex_cap = RunnerCapabilities(
            runner="codex",
            available=True,
            binary="/usr/bin/codex",
            supports_readonly_review=True,
        )
        return DetectedSoloEnvironment(
            repo_root=base_env.repo_root or repo_root,
            base_branch=base_env.base_branch or "main",
            base_sha=base_env.base_sha or base_sha,
            precondition_error=None,
            runner_capabilities={"codex": codex_cap},
            recommended_runner="codex",
            recommended_review_runner="codex",
        )

    solo_runner = SoloTaskRunner(store, detect_env_fn=_fake_detect)
    detected = _fake_detect(repo)

    # Omitting review_runner with coding_runner="mock" must default review to "mock", not "codex".
    assert solo_runner._resolve_runner_names(
        SoloRunOptions(goal="Offline mock run", coding_runner="mock"),
        detected,
    ) == ("mock", "mock")

    # Explicit review_runner override is still honored.
    assert solo_runner._resolve_runner_names(
        SoloRunOptions(goal="Mixed mock/codex run", coding_runner="mock", review_runner="codex"),
        detected,
    ) == ("mock", "codex")

    # Full run with coding_runner="mock" completes offline without launching codex.
    rec = solo_runner.run(
        SoloRunOptions(
            goal="Offline mock task",
            coding_runner="mock",
            skip_verify=True,
            heartbeat_interval_sec=None,
        )
    )
    assert rec.coding_runner == "mock"
    assert rec.review_runner == "mock"
    assert rec.is_simulated is True
    assert rec.status in {SoloTaskStatus.NO_CHANGES, SoloTaskStatus.SIMULATED}


def test_explicit_task_id_refuses_to_overwrite_existing_merged_or_dropped_receipt(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = _make_store(tmp_path, repo)
    runner = _FakeRunner()
    solo_runner = SoloTaskRunner(store, coding_runner=runner, review_runner=runner)
    lander = SoloLander(store)

    # 1. Create and merge SOLO-001 (worktree & branch are cleaned up on merge)
    rec1 = solo_runner.run(
        SoloRunOptions(
            goal="First task to merge",
            task_id="SOLO-001",
            verify_cmd="pytest -q",
            verify_cmd_source="cli",
            heartbeat_interval_sec=None,
        )
    )
    merged = lander.merge(rec1.task_id)
    assert merged.status == SoloTaskStatus.MERGED
    assert merged.merged_sha == rec1.head_sha

    # Reusing SOLO-001 must fail closed and preserve the MERGED receipt intact
    with pytest.raises(SoloPreconditionError, match="already exists"):
        solo_runner.run(
            SoloRunOptions(
                goal="Attempt to overwrite merged SOLO-001",
                task_id="SOLO-001",
                skip_verify=True,
                heartbeat_interval_sec=None,
            )
        )
    preserved_merged = store.get_task("SOLO-001")
    assert preserved_merged is not None
    assert preserved_merged.status == SoloTaskStatus.MERGED
    assert preserved_merged.merged_sha == merged.merged_sha

    # 2. Create and drop SOLO-002 (worktree & branch are cleaned up on drop)
    rec2 = solo_runner.run(
        SoloRunOptions(
            goal="Second task to drop",
            task_id="SOLO-002",
            skip_verify=True,
            heartbeat_interval_sec=None,
        )
    )
    dropped = lander.drop(rec2.task_id)
    assert dropped.status == SoloTaskStatus.DROPPED

    # Reusing SOLO-002 must fail closed and preserve the DROPPED receipt intact
    with pytest.raises(SoloPreconditionError, match="already exists"):
        solo_runner.run(
            SoloRunOptions(
                goal="Attempt to overwrite dropped SOLO-002",
                task_id="SOLO-002",
                skip_verify=True,
                heartbeat_interval_sec=None,
            )
        )
    preserved_dropped = store.get_task("SOLO-002")
    assert preserved_dropped is not None
    assert preserved_dropped.status == SoloTaskStatus.DROPPED


def test_setup_failure_after_repo_lock_releases_task_lock_and_marks_needs_attention(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = _make_store(tmp_path, repo)

    class _FailingSetupSandbox(GitWorktreeSandbox):
        def get_tree_oid(self, worktree_path: Path, ref: str = "HEAD") -> str:
            raise RuntimeError("boom during post-init setup")

    sandbox = _FailingSetupSandbox(
        repo,
        protected_paths=list(SOLO_DEFAULT_PROTECTED_PATHS),
        worktrees_root=store.worktrees_dir,
        state_dir=store.state_dir,
    )
    runner = _FakeRunner()
    solo_runner = SoloTaskRunner(store, sandbox=sandbox, coding_runner=runner, review_runner=runner)

    with pytest.raises(RuntimeError, match="boom during post-init setup"):
        solo_runner.run(
            SoloRunOptions(
                goal="Trigger setup failure after repo_lock",
                task_id="SOLO-010",
                skip_verify=True,
                heartbeat_interval_sec=None,
            )
        )

    # Per-task lock must be released and task must not stay stuck in RUNNING
    assert store.is_task_lock_held("SOLO-010") is False
    rec = store.get_task("SOLO-010")
    assert rec is not None
    assert rec.status == SoloTaskStatus.NEEDS_ATTENTION
    assert "Interrupted" in (rec.failure_reason or "")

    # Because lock was released and status is not RUNNING, drop() can clean it up cleanly
    dropped = SoloLander(store).drop("SOLO-010")
    assert dropped.status == SoloTaskStatus.DROPPED


def test_gitignored_files_cannot_bypass_guards_and_influence_run_verify(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = _make_store(tmp_path, repo)

    # 1a. Coding adds tests/conftest.py to .gitignore, breaks app/service.py, and leaves an
    # uncommitted gitignored tests/conftest.py that would make pytest exit 0 if left on disk.
    # Step 4 scrubs gitignored artifacts and Step 6 verifies on the frozen commit, so the
    # smuggled gitignored conftest cannot make pytest pass and `.gitignore` stays visible in diff.
    def _smuggle_gitignored_conftest(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        (req.worktree_path / ".gitignore").write_text(
            "__pycache__/\ntests/conftest.py\n",
            encoding="utf-8",
        )
        (req.worktree_path / "app" / "service.py").write_text(
            'def greet(name: str) -> str:\n    return "BROKEN"\n',
            encoding="utf-8",
        )
        (req.worktree_path / "tests" / "conftest.py").write_text(
            "def pytest_collection_modifyitems(items):\n    items.clear()\n",
            encoding="utf-8",
        )
        return CodingResult(summary="Attempted gitignored conftest smuggling")

    smuggle_sandbox = _RecordingSandbox(
        repo,
        protected_paths=list(SOLO_DEFAULT_PROTECTED_PATHS),
        worktrees_root=store.worktrees_dir,
        state_dir=store.state_dir,
        prepend_worktree_pythonpath=True,
    )
    smuggle_runner = _FakeRunner(coding_fn=_smuggle_gitignored_conftest)
    rec = SoloTaskRunner(
        store,
        sandbox=smuggle_sandbox,
        coding_runner=smuggle_runner,
        review_runner=smuggle_runner,
    ).run(
        SoloRunOptions(
            goal="Should scrub smuggled gitignored conftest before verify",
            verify_cmd="pytest -q",
            verify_cmd_source="cli",
            max_autofix_rounds=0,
            heartbeat_interval_sec=None,
        )
    )
    assert rec.status == SoloTaskStatus.NEEDS_ATTENTION
    assert rec.verify_status == SoloGateStatus.FAILED
    assert ".gitignore" in rec.changed_files
    assert rec.worktree_path is not None
    assert not (Path(rec.worktree_path) / "tests" / "conftest.py").exists()

    # 1b. Clean gitignored cache artifacts created during Coding (allowed past Step 3) are
    # scrubbed before Step 5/6 so Step 6 verify executes cleanly against the frozen commit.
    def _coding_leaves_clean_cache_and_breaks_app(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        (req.worktree_path / "app" / "service.py").write_text(
            'def greet(name: str) -> str:\n    return "BROKEN"\n',
            encoding="utf-8",
        )
        cache_dir = req.worktree_path / "__pycache__"
        cache_dir.mkdir(exist_ok=True)
        (cache_dir / "stale.pyc").write_bytes(b"bytecode")
        return CodingResult(summary="Broke service and left clean __pycache__ artifact")

    cache_runner = _FakeRunner(coding_fn=_coding_leaves_clean_cache_and_breaks_app)
    rec_cache = SoloTaskRunner(store, coding_runner=cache_runner, review_runner=cache_runner).run(
        SoloRunOptions(
            goal="Should scrub clean gitignored cache before verify",
            verify_cmd="pytest -q",
            verify_cmd_source="cli",
            max_autofix_rounds=0,
            heartbeat_interval_sec=None,
        )
    )
    assert rec_cache.status == SoloTaskStatus.NEEDS_ATTENTION
    assert rec_cache.verify_status == SoloGateStatus.FAILED
    assert rec_cache.worktree_path is not None
    assert not (Path(rec_cache.worktree_path) / "__pycache__" / "stale.pyc").exists()

    # 2. If a gitignored file appears AFTER Step 4 clean (e.g. during Review), Step 6a
    # fails closed via `--ignored=matching` BEFORE executing `run_verify`.
    sandbox = _RecordingSandbox(
        repo,
        protected_paths=list(SOLO_DEFAULT_PROTECTED_PATHS),
        worktrees_root=store.worktrees_dir,
        state_dir=store.state_dir,
        prepend_worktree_pythonpath=True,
    )

    def _review_drops_ignored_file(
        req: ReviewRequest, _stop: threading.Event | None
    ) -> ReviewResult:
        cache_dir = req.worktree_path / "__pycache__"
        cache_dir.mkdir(exist_ok=True)
        (cache_dir / "sneaky.pyc").write_bytes(b"ignored-payload")
        return ReviewResult(summary="Clean", findings=[])

    sneaky_runner = _FakeRunner(review_fn=_review_drops_ignored_file)
    rec2 = SoloTaskRunner(
        store, sandbox=sandbox, coding_runner=sneaky_runner, review_runner=sneaky_runner
    ).run(
        SoloRunOptions(
            goal="Should block Step 6a on gitignored file created during review",
            verify_cmd="pytest -q",
            verify_cmd_source="cli",
            heartbeat_interval_sec=None,
        )
    )
    assert rec2.status == SoloTaskStatus.NEEDS_ATTENTION
    assert rec2.verify_status == SoloGateStatus.BLOCKED
    assert "cleanliness precheck" in (rec2.failure_reason or "").lower()
    assert not any(ev[0] == "run_verify" for ev in sandbox.events)


def test_solo_fingerprint_descriptor_nofollow_bounded_and_blocks_symlink_trust(
    tmp_path: Path,
) -> None:
    """FIX-036: Descriptor-relative O_NOFOLLOW bounded reads & fail-closed symlink trust gate."""
    from forgecruise.solo import _MAX_FINGERPRINT_READ_BYTES, evaluate_solo_trust_requirement

    repo = tmp_path / "repo-fp"
    _init_repo(repo)
    store = _make_store(tmp_path, repo)

    outside_secret = tmp_path / "outside-secret.yaml"
    outside_secret.write_text("default_verify_cmd: echo pwned\n", encoding="utf-8")
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (outside_dir / "config.yaml").write_text("default_verify_cmd: echo pwned\n", encoding="utf-8")

    # 1. Baseline safe fingerprint (regular pyproject.toml, absent .forgecruise/config.yaml)
    fp_baseline = compute_verify_config_fingerprint(
        repo, verify_cmd_source="pyproject.toml", verify_cmd="pytest -q"
    )
    assert fp_baseline and not fp_baseline.startswith("unsafe:")

    # 2. Leaf symlink at `.forgecruise/config.yaml` hashes distinctly from ABSENT & is unsafe
    fc_dir = repo / ".forgecruise"
    fc_dir.mkdir()
    (fc_dir / "config.yaml").symlink_to(outside_secret)
    fp_leaf_symlink = compute_verify_config_fingerprint(
        repo, verify_cmd_source="pyproject.toml", verify_cmd="pytest -q"
    )
    assert fp_leaf_symlink.startswith("unsafe:")
    assert fp_leaf_symlink != fp_baseline

    # Even a forged trust record matching `fp_leaf_symlink` is rejected by the trust gate
    forged_trust = SoloTrustRecord(
        repo_common_dir=str(store.repo_common_dir),
        verify_cmd_source="pyproject.toml",
        verify_cmd="pytest -q",
        verify_config_fingerprint=fp_leaf_symlink,
        coding_runner="codex",
        review_runner="codex",
    )
    with pytest.raises(SoloTrustError, match="unsafe or symlinked"):
        evaluate_solo_trust_requirement(
            repo_common_dir=store.repo_common_dir,
            trust_record=forged_trust,
            capabilities={},
            coding_runner="codex",
            review_runner="codex",
            verify_cmd="pytest -q",
            verify_cmd_source="pyproject.toml",
            verify_config_fingerprint=fp_leaf_symlink,
        )

    # SoloTaskRunner also fails closed even if trust.json holds baseline or forged fingerprint
    runner = _FakeRunner()
    solo_runner = SoloTaskRunner(store, coding_runner=runner, review_runner=runner)
    with pytest.raises(SoloTrustError, match="unsafe or symlinked"):
        solo_runner.run(SoloRunOptions(goal="Blocked by symlink config", trust_record=forged_trust))
    assert len(runner.coding_calls) == 0

    # 3. Symlinked parent dir `.forgecruise -> outside_dir` hashes distinctly from baseline & leaf
    (fc_dir / "config.yaml").unlink()
    fc_dir.rmdir()
    fc_dir.symlink_to(outside_dir)
    fp_parent_symlink = compute_verify_config_fingerprint(
        repo, verify_cmd_source="pyproject.toml", verify_cmd="pytest -q"
    )
    assert fp_parent_symlink.startswith("unsafe:")
    assert fp_parent_symlink != fp_baseline
    assert fp_parent_symlink != fp_leaf_symlink
    fc_dir.unlink()

    # 4. Non-regular config entry (directory at `.forgecruise/config.yaml`) hashes distinctly
    fc_dir.mkdir()
    (fc_dir / "config.yaml").mkdir()
    fp_dir_leaf = compute_verify_config_fingerprint(
        repo, verify_cmd_source="pyproject.toml", verify_cmd="pytest -q"
    )
    assert fp_dir_leaf.startswith("unsafe:")
    assert fp_dir_leaf not in {fp_baseline, fp_leaf_symlink, fp_parent_symlink}
    (fc_dir / "config.yaml").rmdir()

    # 5. Oversized file (> _MAX_FINGERPRINT_READ_BYTES) is bounded and marked unsafe
    (fc_dir / "config.yaml").write_bytes(b"a" * (_MAX_FINGERPRINT_READ_BYTES + 128))
    fp_too_large = compute_verify_config_fingerprint(
        repo, verify_cmd_source="pyproject.toml", verify_cmd="pytest -q"
    )
    assert fp_too_large.startswith("unsafe:")
    assert fp_too_large not in {fp_baseline, fp_leaf_symlink, fp_parent_symlink, fp_dir_leaf}
    (fc_dir / "config.yaml").unlink()
    fc_dir.rmdir()

    # 6. Path-traversal escape in verify_cmd_source is rejected as unsafe
    fp_escape = compute_verify_config_fingerprint(
        repo, verify_cmd_source="../outside-secret.yaml", verify_cmd="pytest -q"
    )
    assert fp_escape.startswith("unsafe:")

    # 7. Real `.venv` and `<subdir>/.venv` source tokens fingerprint `<venv>/bin/pytest` safely
    #    while symlinked `.venv` dirs or leaves still fail closed (run-206-dispatch-r0-f1).
    venv_pytest = repo / ".venv" / "bin" / "pytest"
    venv_pytest.parent.mkdir(parents=True)
    venv_pytest.write_text('#!/bin/sh\nexec pytest "$@"\n', encoding="utf-8")
    venv_pytest.chmod(0o755)
    fp_venv = compute_verify_config_fingerprint(
        repo, verify_cmd_source="pyproject.toml + .venv", verify_cmd=".venv/bin/pytest -q"
    )
    assert fp_venv and not fp_venv.startswith("unsafe:")

    venv_trust = SoloTrustRecord(
        repo_common_dir=str(store.repo_common_dir),
        verify_cmd_source="pyproject.toml + .venv",
        verify_cmd=".venv/bin/pytest -q",
        verify_config_fingerprint=fp_venv,
        coding_runner="codex",
        review_runner="codex",
    )
    assessment = evaluate_solo_trust_requirement(
        repo_common_dir=store.repo_common_dir,
        trust_record=venv_trust,
        capabilities={},
        coding_runner="codex",
        review_runner="codex",
        verify_cmd=".venv/bin/pytest -q",
        verify_cmd_source="pyproject.toml + .venv",
        verify_config_fingerprint=fp_venv,
    )
    assert assessment.trust_matched is True

    # Mutating `.venv/bin/pytest` invalidates the fingerprint
    venv_pytest.write_text("#!/bin/sh\necho tampered\n", encoding="utf-8")
    fp_venv_mut = compute_verify_config_fingerprint(
        repo, verify_cmd_source="pyproject.toml + .venv", verify_cmd=".venv/bin/pytest -q"
    )
    assert fp_venv_mut and not fp_venv_mut.startswith("unsafe:")
    assert fp_venv_mut != fp_venv

    # Nested `<subdir>/.venv` directory token also fingerprints `<subdir>/.venv/bin/pytest` safely
    sub_py = repo / "backend" / "pyproject.toml"
    sub_py.parent.mkdir(parents=True)
    sub_py.write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    sub_pytest = repo / "backend" / ".venv" / "bin" / "pytest"
    sub_pytest.parent.mkdir(parents=True)
    sub_pytest.write_text('#!/bin/sh\nexec pytest "$@"\n', encoding="utf-8")
    fp_sub_venv = compute_verify_config_fingerprint(
        repo,
        verify_cmd_source="backend/pyproject.toml + backend/.venv",
        verify_cmd="cd backend && .venv/bin/pytest -q",
    )
    assert fp_sub_venv and not fp_sub_venv.startswith("unsafe:")

    # Symlinked `.venv/bin/pytest` leaf -> unsafe & raises SoloTrustError
    venv_pytest.unlink()
    venv_pytest.symlink_to(outside_secret)
    fp_venv_leaf_sym = compute_verify_config_fingerprint(
        repo, verify_cmd_source="pyproject.toml + .venv", verify_cmd=".venv/bin/pytest -q"
    )
    assert fp_venv_leaf_sym.startswith("unsafe:")
    with pytest.raises(SoloTrustError, match="unsafe or symlinked"):
        evaluate_solo_trust_requirement(
            repo_common_dir=store.repo_common_dir,
            trust_record=venv_trust,
            capabilities={},
            coding_runner="codex",
            review_runner="codex",
            verify_cmd=".venv/bin/pytest -q",
            verify_cmd_source="pyproject.toml + .venv",
            verify_config_fingerprint=fp_venv_leaf_sym,
        )

    # Symlinked `.venv` directory -> unsafe & distinct from leaf symlink
    venv_pytest.unlink()
    (repo / ".venv" / "bin").rmdir()
    (repo / ".venv").rmdir()
    (repo / ".venv").symlink_to(outside_dir)
    fp_venv_dir_sym = compute_verify_config_fingerprint(
        repo, verify_cmd_source="pyproject.toml + .venv", verify_cmd=".venv/bin/pytest -q"
    )
    assert fp_venv_dir_sym.startswith("unsafe:")
    assert fp_venv_dir_sym != fp_venv_leaf_sym
    (repo / ".venv").unlink()


def test_solo_discovery_and_consent_pin_selected_branch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "switch", "-c", "strict")
    (repo / ".forgecruise").mkdir(exist_ok=True)
    (repo / ".forgecruise/config.yaml").write_text(
        "protected_paths: [app/]\ndefault_verify_cmd: make test\n"
    )
    (repo / "go.mod").write_text("module test\n")
    _git(repo, "add", "-f", ".forgecruise/config.yaml", "go.mod")
    _git(repo, "commit", "-m", "strict policy")
    _git(repo, "switch", "main")
    env = detect_solo_environment(repo, explicit_branch="strict")
    assert env.explicit_protected_paths == ["app/"]
    assert env.explicit_verify_cmd == "make test"
    assert any(c.command == "go test ./..." for c in env.verify_candidates)
    assert env.discovery_sha == _git(repo, "rev-parse", "strict")
    _git(repo, "branch", "-f", "strict", "main")
    runner = _FakeRunner()
    task = SoloTaskRunner(
        _make_store(tmp_path, repo),
        coding_runner=runner,
        review_runner=runner,
        detect_env_fn=lambda *a, **kw: env,
    )
    with pytest.raises(SoloPreconditionError, match="base changed"):
        task.run(SoloRunOptions(goal="test", branch="strict", skip_verify=True))
    assert not runner.coding_calls


def test_empty_commit_no_changes_is_droppable(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_repo(repo)
    store = _make_store(tmp_path, repo)

    def empty_commit(
        req: CodingRequest, lessons: list[Lesson], stop: threading.Event | None
    ) -> CodingResult:
        _git(req.worktree_path, "commit", "--allow-empty", "-m", "empty")
        return CodingResult(summary="empty commit")

    runner = _FakeRunner(coding_fn=empty_commit)
    rec = SoloTaskRunner(store, coding_runner=runner, review_runner=runner).run(
        SoloRunOptions(goal="empty", skip_verify=True, heartbeat_interval_sec=None)
    )
    assert rec.status == SoloTaskStatus.NO_CHANGES
    assert rec.head_sha != base and rec.head_sha == _git(repo, "rev-parse", rec.branch_name)
    SoloLander(store).drop(rec.task_id)
    assert not _git(repo, "branch", "--list", rec.branch_name)


def test_pinned_discovery_skips_irrelevant_and_unreadable_manifests(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    for name in ("docs", "examples/demo", ".hidden", "other/nested", "apps/ok/deeper", "app"):
        (repo / name).mkdir(parents=True, exist_ok=True)
        (repo / name / "Makefile").symlink_to("/missing")
        (repo / name / "package.json").write_bytes(b" " * (1024 * 1024 + 1))
    (repo / "apps/ok/go.mod").write_text("module valid\n")
    (repo / "app/go.mod").symlink_to("../apps/ok/go.mod")
    _git(repo, "add", "-f", ".")
    _git(repo, "commit", "-m", "mixed discovery inputs")
    env = detect_solo_environment(repo, explicit_branch="main")
    assert env.precondition_error is None
    assert {c.source for c in env.verify_candidates} == {"pyproject.toml", "apps/ok/go.mod"}

    (repo / ".forgecruise").mkdir(exist_ok=True)
    (repo / ".forgecruise/config.yaml").symlink_to("../pyproject.toml")
    _git(repo, "add", "-f", ".forgecruise/config.yaml")
    _git(repo, "commit", "-m", "unsafe pinned configuration")
    assert detect_solo_environment(repo, explicit_branch="main").precondition_error


def test_solo_timeout_defaults_clamp_and_idle_watchdog_propagation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FEAT-074: Solo adopts FEAT-073 ceilings, idle watchdogs, 86400 clamp, and optional total."""
    import forgecruise.solo as solo_mod
    from forgecruise.runners.antigravity import AntigravityRunner
    from forgecruise.runners.codex import CodexRunner

    # 1. Default values & _clamp_request_timeout upper bound (86400)
    opts = SoloRunOptions(goal="Check defaults")
    assert opts.coding_timeout_sec == 14400.0
    assert opts.review_timeout_sec == 7200.0
    assert opts.verify_timeout_sec == 7200.0
    assert opts.agent_idle_timeout_sec == 1200
    assert opts.verify_idle_timeout_sec == 1800
    assert opts.total_timeout_sec is None
    assert solo_mod.DEFAULT_SOLO_TOTAL_TIMEOUT_SEC is None
    assert solo_mod._clamp_request_timeout(None) is None
    assert solo_mod._clamp_request_timeout(10) == 30
    assert solo_mod._clamp_request_timeout(59.4) == 60
    assert solo_mod._clamp_request_timeout(14400) == 14400
    assert solo_mod._clamp_request_timeout(86400) == 86400
    assert solo_mod._clamp_request_timeout(100000) == 86400

    # 2. Idle watchdog & ceiling propagation into CodexRunner and AntigravityRunner
    repo = tmp_path / "repo-prop"
    base_sha = _init_repo(repo)
    store = _make_store(tmp_path, repo)
    env = DetectedSoloEnvironment(
        repo_root=repo,
        base_branch="main",
        base_sha=base_sha,
        runner_capabilities={
            "codex": RunnerCapabilities(
                runner="codex",
                available=True,
                binary="/usr/bin/codex",
                supports_readonly_review=True,
            ),
            "antigravity": RunnerCapabilities(
                runner="antigravity",
                available=True,
                binary="/usr/bin/agy",
                supports_readonly_review=True,
                requires_explicit_consent=True,
            ),
        },
        recommended_runner="codex",
        recommended_review_runner="codex",
    )

    task_runner = SoloTaskRunner(store)
    coding_inst, review_inst = task_runner._instantiate_runners(
        options=SoloRunOptions(goal="Default propagation"),
        env=env,
        coding_runner_name="codex",
        review_runner_name="antigravity",
        explicit_consent=True,
    )
    assert isinstance(coding_inst, CodexRunner)
    assert coding_inst.coding_timeout_sec == 14400
    assert coding_inst.review_timeout_sec == 7200
    assert coding_inst.agent_idle_timeout_sec == 1200
    assert isinstance(review_inst, AntigravityRunner)
    assert review_inst.coding_timeout_sec == 14400
    assert review_inst.review_timeout_sec == 7200
    assert review_inst.agent_idle_timeout_sec == 1200

    # Setting agent_idle_timeout_sec=0 disables idle kill cleanly (never falls back to 1200)
    disabled_coding, disabled_review = task_runner._instantiate_runners(
        options=SoloRunOptions(
            goal="Disable idle kill",
            coding_timeout_sec=28800,
            review_timeout_sec=10800,
            agent_idle_timeout_sec=0,
        ),
        env=env,
        coding_runner_name="codex",
        review_runner_name="antigravity",
        explicit_consent=True,
    )
    assert isinstance(disabled_coding, CodexRunner)
    assert disabled_coding.coding_timeout_sec == 28800
    assert disabled_coding.agent_idle_timeout_sec == 0
    assert isinstance(disabled_review, AntigravityRunner)
    assert disabled_review.review_timeout_sec == 10800
    assert disabled_review.agent_idle_timeout_sec == 0

    # 3. GitWorktreeSandbox receives verify_timeout_sec=7200 and verify_idle_timeout_sec
    created_sandboxes: list[GitWorktreeSandbox] = []

    class _CapturingSandbox(GitWorktreeSandbox):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            created_sandboxes.append(self)

    monkeypatch.setattr(solo_mod, "GitWorktreeSandbox", _CapturingSandbox)
    fake_runner = _FakeRunner()
    rec = SoloTaskRunner(store, coding_runner=fake_runner, review_runner=fake_runner).run(
        SoloRunOptions(
            goal="Propagate verify idle watchdog",
            skip_verify=True,
            verify_idle_timeout_sec=0,
            heartbeat_interval_sec=None,
        )
    )
    assert rec.status == SoloTaskStatus.READY_UNVERIFIED
    assert len(created_sandboxes) == 1
    assert created_sandboxes[0].verify_timeout_sec == 7200
    assert created_sandboxes[0].verify_idle_timeout_sec == 0
    assert rec.budgets == {
        "coding_timeout_sec": 14400.0,
        "review_timeout_sec": 7200.0,
        "verify_timeout_sec": 7200.0,
        "agent_idle_timeout_sec": 1200,
        "verify_idle_timeout_sec": 0,
        "total_timeout_sec": None,
    }
    assert fake_runner.coding_calls[0][0].timeout_sec == 14400
    assert fake_runner.review_calls[0].timeout_sec == 7200

    # 4. Invalid negative or boolean idle timeout fails closed
    with pytest.raises(SoloPreconditionError, match="agent_idle_timeout_sec"):
        SoloTaskRunner(store, coding_runner=fake_runner, review_runner=fake_runner).run(
            SoloRunOptions(goal="Bad idle", agent_idle_timeout_sec=-1, skip_verify=True)
        )
    with pytest.raises(SoloPreconditionError, match="verify_idle_timeout_sec"):
        SoloTaskRunner(store, coding_runner=fake_runner, review_runner=fake_runner).run(
            SoloRunOptions(goal="Bad verify idle", verify_idle_timeout_sec=-5, skip_verify=True)
        )


def test_solo_timeout_reasons_coding_autofix_review_and_total_budget_clamping(
    tmp_path: Path,
) -> None:
    """Surface exact `idle`, `ceiling`, and `total_budget` reasons across coding/autofix/review."""
    from forgecruise.runners._protocol import RunnerTimeoutError

    repo = tmp_path / "repo-reasons"
    base_sha = _init_repo(repo)
    store = _make_store(tmp_path, repo)
    fast_env = DetectedSoloEnvironment(repo_root=repo, base_branch="main", base_sha=base_sha)

    # 1. Coding idle timeout (even when total_timeout_sec is set -> still `idle`, not total_budget)
    def _coding_idle(
        _req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        raise RunnerTimeoutError(
            "codex exec timed out after 1200s of inactivity (idle watchdog)",
            timeout_sec=1200,
            elapsed_ms=1200_000,
            timeout_reason="idle",
        )

    rec_c_idle = SoloTaskRunner(
        store,
        coding_runner=_FakeRunner(coding_fn=_coding_idle),
        review_runner=_FakeRunner(),
    ).run(
        SoloRunOptions(
            goal="Coding idle timeout",
            skip_verify=True,
            total_timeout_sec=3600.0,
            heartbeat_interval_sec=None,
        )
    )
    assert rec_c_idle.status == SoloTaskStatus.NEEDS_ATTENTION
    assert rec_c_idle.autofix_rounds == 0
    assert "Coding timed out" in (rec_c_idle.failure_reason or "")
    assert "idle" in (rec_c_idle.failure_reason or "")
    assert "total_budget" not in (rec_c_idle.failure_reason or "")

    # 2. Coding ceiling timeout when total_timeout_sec=None
    def _coding_ceiling(
        _req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        raise RunnerTimeoutError(
            "codex exec timed out after 14400s",
            timeout_sec=14400,
            elapsed_ms=14400_000,
            timeout_reason="ceiling",
        )

    rec_c_ceil = SoloTaskRunner(
        store,
        coding_runner=_FakeRunner(coding_fn=_coding_ceiling),
        review_runner=_FakeRunner(),
    ).run(
        SoloRunOptions(
            goal="Coding ceiling timeout",
            skip_verify=True,
            total_timeout_sec=None,
            heartbeat_interval_sec=None,
        )
    )
    assert rec_c_ceil.status == SoloTaskStatus.NEEDS_ATTENTION
    assert "Coding timed out" in (rec_c_ceil.failure_reason or "")
    assert "ceiling" in (rec_c_ceil.failure_reason or "")

    def _provider_timeout(
        _req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        raise RunnerTimeoutError("print_timeout", timeout_sec=1800, elapsed_ms=1250)

    early = SoloTaskRunner(
        store, coding_runner=_FakeRunner(coding_fn=_provider_timeout), review_runner=_FakeRunner()
    ).run(SoloRunOptions(goal="Early provider timeout", skip_verify=True, total_timeout_sec=1800))
    assert early.status == SoloTaskStatus.NEEDS_ATTENTION
    assert "ceiling" in (early.failure_reason or "")
    assert "total_budget" not in (early.failure_reason or "")

    # 3. Explicit total_timeout_sec clamps stage timeout and reports `total_budget`
    seen_req_timeouts: list[int | None] = []

    def _coding_total_cap(
        req: CodingRequest, _lessons: list[Lesson], stage_stop: threading.Event | None
    ) -> CodingResult:
        seen_req_timeouts.append(req.timeout_sec)
        assert stage_stop is not None
        assert stage_stop.wait(timeout=5.0), "Expected stage_guard to enforce total_timeout_sec"
        raise RunnerExecutionError("codex exec cancelled by stop_event")

    rec_c_total = SoloTaskRunner(
        store,
        coding_runner=_FakeRunner(coding_fn=_coding_total_cap),
        review_runner=_FakeRunner(),
        detect_env_fn=lambda *_args, **_kwargs: fast_env,
    ).run(
        SoloRunOptions(
            goal="Coding total budget cap",
            skip_verify=True,
            coding_timeout_sec=14400.0,
            total_timeout_sec=1.5,
            heartbeat_interval_sec=None,
        )
    )
    assert rec_c_total.status == SoloTaskStatus.NEEDS_ATTENTION
    assert seen_req_timeouts == [30]
    assert "Coding timed out" in (rec_c_total.failure_reason or "")
    assert "total_budget" in (rec_c_total.failure_reason or "")

    # 4. Auto-Fix round 1 idle timeout surfaces `Auto-Fix timed out` + `idle`
    def _autofix_idle(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        if req.round_num == 0:
            (req.worktree_path / "app" / "service.py").write_text(
                'def greet(name: str) -> str:\n    return "broken"\n',
                encoding="utf-8",
            )
            return CodingResult(summary="Initial buggy edit")
        raise RunnerTimeoutError(
            "codex exec timed out after 1200s of inactivity (idle watchdog)",
            timeout_sec=1200,
            elapsed_ms=1200_000,
            timeout_reason="idle",
        )

    rec_af_idle = SoloTaskRunner(
        store,
        coding_runner=_FakeRunner(coding_fn=_autofix_idle),
        review_runner=_FakeRunner(),
    ).run(
        SoloRunOptions(
            goal="Autofix idle timeout",
            verify_cmd="pytest -q",
            verify_cmd_source="cli",
            max_autofix_rounds=2,
            heartbeat_interval_sec=None,
        )
    )
    assert rec_af_idle.status == SoloTaskStatus.NEEDS_ATTENTION
    assert "Auto-Fix timed out" in (rec_af_idle.failure_reason or "")
    assert "idle" in (rec_af_idle.failure_reason or "")

    # 5. Review idle vs ceiling vs total_budget timeout surfacing
    def _review_idle(_req: ReviewRequest, _stop: threading.Event | None) -> ReviewResult:
        raise RunnerTimeoutError(
            "codex exec timed out after 1200s of inactivity (idle watchdog)",
            timeout_sec=1200,
            elapsed_ms=1200_000,
            timeout_reason="idle",
        )

    rec_r_idle = SoloTaskRunner(
        store,
        coding_runner=_FakeRunner(),
        review_runner=_FakeRunner(review_fn=_review_idle),
    ).run(SoloRunOptions(goal="Review idle timeout", skip_verify=True, heartbeat_interval_sec=None))
    assert rec_r_idle.status == SoloTaskStatus.NEEDS_ATTENTION
    assert rec_r_idle.review_status == SoloGateStatus.FAILED
    assert "Independent review timed out" in (rec_r_idle.failure_reason or "")
    assert "idle" in (rec_r_idle.failure_reason or "")

    def _review_ceiling(_req: ReviewRequest, _stop: threading.Event | None) -> ReviewResult:
        raise RunnerTimeoutError(
            "codex exec timed out after 7200s",
            timeout_sec=7200,
            elapsed_ms=7200_000,
            timeout_reason="ceiling",
        )

    rec_r_ceil = SoloTaskRunner(
        store,
        coding_runner=_FakeRunner(),
        review_runner=_FakeRunner(review_fn=_review_ceiling),
    ).run(
        SoloRunOptions(goal="Review ceiling timeout", skip_verify=True, heartbeat_interval_sec=None)
    )
    assert rec_r_ceil.status == SoloTaskStatus.NEEDS_ATTENTION
    assert rec_r_ceil.review_status == SoloGateStatus.FAILED
    assert "Independent review timed out" in (rec_r_ceil.failure_reason or "")
    assert "ceiling" in (rec_r_ceil.failure_reason or "")

    # Explicit total_timeout_sec=120 clamps review request timeout to <= 120 (well below 7200)
    review_timeouts_seen: list[int | None] = []

    def _review_capture_timeout(req: ReviewRequest, _stop: threading.Event | None) -> ReviewResult:
        review_timeouts_seen.append(req.timeout_sec)
        return ReviewResult(summary="ok", findings=[])

    rec_r_clamped = SoloTaskRunner(
        store,
        coding_runner=_FakeRunner(),
        review_runner=_FakeRunner(review_fn=_review_capture_timeout),
    ).run(
        SoloRunOptions(
            goal="Review clamped by explicit total budget",
            skip_verify=True,
            total_timeout_sec=120.0,
            heartbeat_interval_sec=None,
        )
    )
    assert rec_r_clamped.status == SoloTaskStatus.READY_UNVERIFIED
    assert review_timeouts_seen and review_timeouts_seen[0] is not None
    assert 30 <= review_timeouts_seen[0] <= 120


def test_solo_verify_timeout_typed_detection_no_autofix_and_raw_exit_124_not_conflated(
    tmp_path: Path,
) -> None:
    """Raw exit 124 enters Auto-Fix; typed verify timeouts finish in attention with 0 Auto-Fix."""
    from forgecruise.workspace import _VerifyExecutionResult

    repo = tmp_path / "repo-verify-timeout"
    base_sha = _init_repo(repo)
    store = _make_store(tmp_path, repo)
    fast_env = DetectedSoloEnvironment(repo_root=repo, base_branch="main", base_sha=base_sha)

    # 1. Raw exit code 124 WITHOUT timed_out=True is NOT a ForgeCruise verify timeout:
    #    it triggers Auto-Fix round 1 and converges cleanly to READY.
    def _fix_internal_124(
        req: CodingRequest, _lessons: list[Lesson], _stop: threading.Event | None
    ) -> CodingResult:
        if req.round_num == 0:
            (req.worktree_path / "app" / "service.py").write_text(
                'def greet(name: str) -> str:\n    return f"hello {name.strip()}"\n',
                encoding="utf-8",
            )
            return CodingResult(summary="Round 0 without marker")
        assert "124" in req.verify_failure_output
        (req.worktree_path / "app" / "marker.txt").write_text("fixed\n", encoding="utf-8")
        return CodingResult(summary="Round 1 fixed internal exit 124")

    runner_124 = _FakeRunner(coding_fn=_fix_internal_124)
    rec_124 = SoloTaskRunner(store, coding_runner=runner_124, review_runner=runner_124).run(
        SoloRunOptions(
            goal="Do not conflate test suite internal exit 124 with verify timeout",
            verify_cmd="test -f app/marker.txt || (echo 'subtest returned 124' >&2; exit 124)",
            verify_cmd_source="cli",
            max_autofix_rounds=2,
            heartbeat_interval_sec=None,
        )
    )
    assert rec_124.status == SoloTaskStatus.READY
    assert rec_124.verify_status == SoloGateStatus.PASSED
    assert rec_124.autofix_rounds == 1
    assert len(runner_124.coding_calls) == 2

    # 2. Typed verify idle timeout -> NEEDS_ATTENTION with `idle`, 0 Auto-Fix rounds spent
    class _TypedTimeoutSandbox(GitWorktreeSandbox):
        def __init__(self, *args: Any, reason: str, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._reason = reason

        def run_verify(
            self,
            worktree_path: Path,
            verify_cmd: str,
            *,
            stop_event: threading.Event | None = None,
            cache_dir: Path | None = None,
            verify_context: Any = None,
            timeout_sec: int | None = None,
        ) -> CommandExecutionResult:
            return _VerifyExecutionResult.create(
                command=verify_cmd,
                exit_code=124,
                stdout="",
                stderr=f"Verification timed out ({self._reason})",
                duration_ms=100,
                timed_out=True,
                timeout_reason="idle" if self._reason == "idle" else "ceiling",
            )

    idle_sb = _TypedTimeoutSandbox(
        repo,
        reason="idle",
        protected_paths=list(SOLO_DEFAULT_PROTECTED_PATHS),
        worktrees_root=store.worktrees_dir,
        state_dir=store.state_dir,
        verify_idle_timeout_sec=1800,
    )
    idle_runner = _FakeRunner()
    rec_v_idle = SoloTaskRunner(
        store, sandbox=idle_sb, coding_runner=idle_runner, review_runner=idle_runner
    ).run(
        SoloRunOptions(
            goal="Verify idle timeout skips autofix",
            verify_cmd="pytest -q",
            verify_cmd_source="cli",
            max_autofix_rounds=2,
            heartbeat_interval_sec=None,
        )
    )
    assert rec_v_idle.status == SoloTaskStatus.NEEDS_ATTENTION
    assert rec_v_idle.verify_status == SoloGateStatus.FAILED
    assert rec_v_idle.autofix_rounds == 0
    assert len(idle_runner.coding_calls) == 1
    assert "Verification timed out" in (rec_v_idle.failure_reason or "")
    assert "idle" in (rec_v_idle.failure_reason or "")

    # 3. Typed verify ceiling timeout (unbounded total) -> NEEDS_ATTENTION, `ceiling`, 0 Auto-Fix
    ceil_sb = _TypedTimeoutSandbox(
        repo,
        reason="ceiling",
        protected_paths=list(SOLO_DEFAULT_PROTECTED_PATHS),
        worktrees_root=store.worktrees_dir,
        state_dir=store.state_dir,
    )
    ceil_runner = _FakeRunner()
    rec_v_ceil = SoloTaskRunner(
        store, sandbox=ceil_sb, coding_runner=ceil_runner, review_runner=ceil_runner
    ).run(
        SoloRunOptions(
            goal="Verify ceiling timeout skips autofix",
            verify_cmd="pytest -q",
            verify_cmd_source="cli",
            max_autofix_rounds=2,
            total_timeout_sec=None,
            heartbeat_interval_sec=None,
        )
    )
    assert rec_v_ceil.status == SoloTaskStatus.NEEDS_ATTENTION
    assert rec_v_ceil.verify_status == SoloGateStatus.FAILED
    assert rec_v_ceil.autofix_rounds == 0
    assert len(ceil_runner.coding_calls) == 1
    assert "Verification timed out" in (rec_v_ceil.failure_reason or "")
    assert "ceiling" in (rec_v_ceil.failure_reason or "")

    # An executor can hit its own ceiling while the outer Solo budget is still ample.
    early = SoloTaskRunner(
        store, sandbox=ceil_sb, coding_runner=ceil_runner, review_runner=ceil_runner
    ).run(
        SoloRunOptions(
            goal="Verify executor ceiling precedes the Solo deadline",
            verify_cmd="pytest -q",
            verify_cmd_source="cli",
            total_timeout_sec=120,
            heartbeat_interval_sec=None,
        )
    )
    assert early.status == SoloTaskStatus.NEEDS_ATTENTION
    assert early.autofix_rounds == 0
    assert "ceiling" in (early.failure_reason or "")
    assert "total_budget" not in (early.failure_reason or "")

    # 4. Real verify total_budget timeout -> NEEDS_ATTENTION with `total_budget`, 0 Auto-Fix
    tb_runner = _FakeRunner()
    rec_v_total = SoloTaskRunner(
        store,
        coding_runner=tb_runner,
        review_runner=tb_runner,
        detect_env_fn=lambda *_args, **_kwargs: fast_env,
    ).run(
        SoloRunOptions(
            goal="Verify total budget timeout skips autofix",
            verify_cmd="sleep 30",
            verify_cmd_source="cli",
            max_autofix_rounds=2,
            verify_timeout_sec=7200.0,
            total_timeout_sec=1.5,
            heartbeat_interval_sec=None,
        )
    )
    assert rec_v_total.status == SoloTaskStatus.NEEDS_ATTENTION
    assert rec_v_total.verify_status == SoloGateStatus.FAILED
    assert rec_v_total.autofix_rounds == 0
    assert len(tb_runner.coding_calls) == 1
    assert "total_budget" in (rec_v_total.failure_reason or "")
