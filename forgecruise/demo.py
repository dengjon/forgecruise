"""Realistic self-contained demo workspace factory for `forgecruise serve --demo-workspace`."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from forgecruise.config import (
    BoundaryPolicyConfig,
    ProjectConfig,
    runtime_db_path,
    save_config,
    specs_root_path,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.harness.lessons import FilesystemLessonStore, LessonInjector
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    FindingSeverity,
    Lesson,
    LessonStatus,
    SpecKind,
    utc_now_iso,
)
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox


def _resolve_git_bin() -> str:
    git_bin = shutil.which("git")
    if git_bin is None:
        raise FileNotFoundError("Required `git` binary was not found on PATH.")
    return git_bin


def create_demo_workspace(workspace_dir: Path) -> Path:
    """Populate a realistic temporary Git repository across all Spec states, runs, and lessons."""
    repo = workspace_dir / "forgecruise-demo"
    repo.mkdir(parents=True, exist_ok=True)
    git_cmd = [_resolve_git_bin(), "-c", "core.hooksPath=/dev/null"]
    subprocess.run([*git_cmd, "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run([*git_cmd, "config", "user.name", "ForgeCruise Demo"], cwd=repo, check=True)
    subprocess.run(
        [*git_cmd, "config", "user.email", "demo@forgecruise.local"], cwd=repo, check=True
    )

    (repo / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["."]\n', encoding="utf-8"
    )
    (repo / "app").mkdir(exist_ok=True)
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "core.py").write_text(
        "def status_label() -> str:\n    return 'operational'\n",
        encoding="utf-8",
    )
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_core.py").write_text(
        "from app.core import status_label\n\n\n"
        "def test_status_label() -> None:\n"
        "    assert status_label() == 'operational'\n",
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text(".forgecruise/state/\n__pycache__/\n", encoding="utf-8")
    subprocess.run([*git_cmd, "add", "."], cwd=repo, check=True)
    subprocess.run(
        [*git_cmd, "commit", "-m", "chore: initialize demo repository"],
        cwd=repo,
        check=True,
    )
    subprocess.run([*git_cmd, "branch", "feat/telemetry-bus"], cwd=repo, check=True)

    cfg = ProjectConfig(
        project_name="forgecruise-demo",
        default_branch="main",
        default_verify_cmd="pytest -q",
        protected_paths=["tests/", ".github/", ".forgecruise/"],
        boundary_policy=BoundaryPolicyConfig(),
    )
    save_config(repo, cfg)
    specs_root = specs_root_path(repo, cfg)
    spec_store = FilesystemSpecStore(specs_root, repo_root=repo)
    spec_store.ensure_dirs()
    lesson_store = FilesystemLessonStore(specs_root / "lessons")

    active_lesson = Lesson(
        id="LES-001",
        title="Keep FastAPI endpoints strictly read-only and sync OpenAPI types",
        status=LessonStatus.ACTIVE,
        applies_to_kinds=[SpecKind.FEAT, SpecKind.FIX, SpecKind.REFACTOR, SpecKind.PERF],
        path_globs=["app/**"],
        cue="Adding or modifying HTTP endpoints or response schemas",
        guidance="Expose GET/SSE routes only and keep generated TypeScript schemas synchronized.",
        counterexample="Adding mutation POST endpoints introduces dual-write state drift.",
        source_run_id=None,
        created_at=utc_now_iso(),
    )
    lesson_store.save_lesson(active_lesson)

    # 1. Zero-touch merged spec on feat/telemetry-bus (with 1-round Blocker -> Auto-Fix)
    s_merged = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="normalize-event-cursor",
        title="Normalize SSE event cursor pagination",
        target_branch="feat/telemetry-bus",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(s_merged.id)

    # 2. Protected-branch spec pausing at awaiting_pr_approval
    s_pr_gate = spec_store.create_spec(
        kind=SpecKind.REFACTOR,
        slug="streamline-wal-queries",
        title="Streamline SQLite WAL timeline queries",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(s_pr_gate.id)

    # 3. Path boundary violation spec
    s_boundary = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="guard-protected-tests",
        title="Fix edge-case assertion helper",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(s_boundary.id)

    # 4. Feature spec awaiting upfront spec_review_required
    s_review_req = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="latency-percentile-cards",
        title="Surface P50 and P95 stage latency cards",
        target_branch="main",
        depends_on=[s_pr_gate.id],
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(s_review_req.id)

    # 5. Ready spec queued on upstream dependency + Draft spec
    s_queued = spec_store.create_spec(
        kind=SpecKind.PERF,
        slug="batch-finding-inserts",
        title="Batch review finding SQLite inserts",
        target_branch="main",
        depends_on=[s_pr_gate.id],
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(s_queued.id)

    spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="custom-host-webhooks",
        title="Explore read-only status badge export",
        target_branch="main",
        allowed_paths=["app/"],
    )

    runner = MockRunner(
        {
            s_merged.id: MockScenario(
                initial_files={
                    "app/cursor.py": "def parse_cursor(raw: str) -> int:\n    return int(raw)\n"
                },
                autofix_files_by_round={
                    1: {
                        "app/cursor.py": (
                            "def parse_cursor(raw: str) -> int:\n"
                            "    return int(raw) if raw.isdigit() else 0\n"
                        )
                    }
                },
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            category="correctness",
                            file_path="app/cursor.py",
                            line=2,
                            title="Unchecked non-numeric cursor raises ValueError",
                            detail="Guard raw.isdigit() before int() conversion.",
                        )
                    ],
                    1: [],
                },
            ),
            s_boundary.id: MockScenario(
                initial_files={
                    "app/helper.py": "OK = True\n",
                    "tests/test_core.py": "def test_tampered() -> None:\n    assert True\n",
                }
            ),
        }
    )

    with RuntimeStore(runtime_db_path(repo)) as store:
        injector = LessonInjector(lesson_store)
        engine = WorkflowEngine(
            repo_root=repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=GitWorktreeSandbox(
                repo,
                protected_paths=cfg.protected_paths,
                boundary_policy=cfg.boundary_policy,
            ),
            runner=runner,
            host=LocalGitAdapter(repo, store),
            lesson_provider=injector.select_for_coding,
        )
        engine.tick(spec_id=s_merged.id)
        engine.tick(spec_id=s_pr_gate.id)
        engine.tick(spec_id=s_boundary.id)

        run1 = store.get_run_detail("run-001")
        if run1 is not None:
            lesson_store.distill_from_run(run1, spec_store.get_spec(s_merged.id))

    return repo
