"""Self-contained temporary demo workspace generator for `forgecruise serve --demo-workspace`."""

from __future__ import annotations

import subprocess
from pathlib import Path

from forgecruise.config import ProjectConfig, runtime_db_path, save_config, specs_root_path
from forgecruise.engine import WorkflowEngine
from forgecruise.harness.evidence import build_evidence_brief
from forgecruise.harness.lessons import FilesystemLessonStore, LessonInjector
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    FindingDisposition,
    FindingSeverity,
    Lesson,
    LessonStatus,
    ReviewFinding,
    SpecKind,
    utc_now_iso,
)
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox


def create_demo_workspace(workspace_dir: Path) -> Path:
    """Populate a realistic temporary Git repository across all Spec states, runs, and lessons."""
    repo = workspace_dir / "forgecruise-demo"
    repo.mkdir(parents=True, exist_ok=True)
    git_cmd = ["/usr/bin/git", "-c", "core.hooksPath=/dev/null"]
    subprocess.run([*git_cmd, "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run([*git_cmd, "config", "user.name", "ForgeCruise Demo"], cwd=repo, check=True)
    subprocess.run(
        [*git_cmd, "config", "user.email", "demo@forgecruise.local"], cwd=repo, check=True
    )

    (repo / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["."]\n', encoding="utf-8"
    )
    (repo / "app").mkdir(exist_ok=True)
    (repo / "app" / "__init__.py").write_text(
        '"""Demo telemetry service package."""\n', encoding="utf-8"
    )
    (repo / "app" / "core.py").write_text(
        '"""Core status helpers."""\n\n\ndef status_label() -> str:\n    return "operational"\n',
        encoding="utf-8",
    )
    (repo / "app" / "queries.py").write_text(
        '"""SQLite WAL query builders for run timelines."""\n\n'
        "from app.core import status_label\n\n\n"
        "def fetch_timeline(run_id: str) -> list[str]:\n"
        "    return [f'{run_id}:{status_label()}']\n",
        encoding="utf-8",
    )
    (repo / "app" / "service.py").write_text(
        '"""Service layer assembling run summaries."""\n\n'
        "from app.queries import fetch_timeline\n\n\n"
        "def load_run_summary(run_id: str) -> dict[str, object]:\n"
        "    return {'run_id': run_id, 'steps': fetch_timeline(run_id)}\n",
        encoding="utf-8",
    )
    (repo / "app" / "api_handler.py").write_text(
        '"""Read-only HTTP handler exposing run summaries."""\n\n'
        "from app.service import load_run_summary\n\n\n"
        "def handle_get_run(run_id: str) -> dict[str, object]:\n"
        "    return load_run_summary(run_id)\n",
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

    # 2. Protected-branch spec pausing at awaiting_pr_approval (showcases EvidenceBrief +
    #    downgraded high-risk security finding audit + 2-hop StructuralDiff blast radius)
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
            s_pr_gate.id: MockScenario(
                initial_files={
                    "app/queries.py": (
                        '"""SQLite WAL query builders for run timelines."""\n\n'
                        "from app.core import status_label\n\n\n"
                        "def fetch_timeline(run_id: str, *, limit: int = 200) -> list[str]:\n"
                        "    bounded = max(1, min(limit, 500))\n"
                        "    return [f'{run_id}:{status_label()}:{bounded}']\n"
                    )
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
            sandbox=GitWorktreeSandbox(repo, protected_paths=cfg.protected_paths),
            runner=runner,
            host=LocalGitAdapter(repo, store),
            lesson_provider=injector.select_for_coding,
        )
        engine.tick(spec_id=s_merged.id)
        engine.tick(spec_id=s_pr_gate.id)
        engine.tick(spec_id=s_boundary.id)

        # Enrich run-002 (awaiting_pr_approval) with a transparent Skeptic-downgraded security
        # blocker so demo users immediately experience Risk & Downgrade Audit alongside
        # StructuralDiff 2-hop blast radius.
        pr_gate_run = store.get_latest_run_for_spec(s_pr_gate.id)
        if pr_gate_run is not None:
            store.add_findings(
                [
                    ReviewFinding(
                        id="find-demo-sec-01",
                        run_id=pr_gate_run.id,
                        round_num=0,
                        severity=FindingSeverity.MINOR,
                        original_severity=FindingSeverity.BLOCKER,
                        category="security",
                        file_path="app/queries.py",
                        line=6,
                        title="Potential unbounded SQLite LIMIT injection in fetch_timeline",
                        detail="Verifier confirmed integer bounds clamp limit to [1, 500].",
                        disposition=FindingDisposition.REFUTED_BY_VERIFIER,
                        disposition_reason=(
                            "Skeptic verified limit is clamped via max(1, min(limit, 500)) "
                            "before binding; surfaced here for transparent human audit."
                        ),
                        poc_status="refuted",
                    )
                ]
            )
            detail = store.get_run_detail(pr_gate_run.id)
            if detail is not None:
                refreshed_brief = build_evidence_brief(
                    spec=spec_store.get_spec(s_pr_gate.id),
                    run=detail,
                    steps=detail.steps,
                    findings=detail.findings,
                    diff_stats=detail.diff_stats,
                    protected_paths=cfg.protected_paths,
                    structural_diff=detail.structural_diff,
                )
                store.save_run_evidence(pr_gate_run.id, evidence_brief=refreshed_brief)

        run1 = store.get_run_detail("run-001")
        if run1 is not None:
            lesson_store.distill_from_run(run1, spec_store.get_spec(s_merged.id))

    return repo
