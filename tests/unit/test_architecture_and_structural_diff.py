"""Unit tests for deterministic AST architecture snapshots, StructuralDiff, and blast radius."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

from forgecruise.harness.architecture import build_architecture_snapshot
from forgecruise.harness.diagnostics import build_harness_snapshot
from forgecruise.harness.evidence import build_evidence_brief, render_evidence_brief_markdown
from forgecruise.harness.structural_diff import compute_structural_diff
from forgecruise.models import (
    BlastRadiusSummary,
    DependencyEdgeChange,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecKind,
    StructuralDiff,
    SymbolChange,
    utc_now_iso,
)
from forgecruise.store import RuntimeStore

REPO_ROOT = Path(__file__).resolve().parents[2]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Engineer")
    _git(repo, "config", "user.email", "test@example.com")


def test_python_and_ts_structural_diff_symbols_signature_and_2hop_blast_radius(
    tmp_path: Path,
) -> None:
    """Verify Python AST + TS export diffs, signature flags, and 2-hop upstream BFS blast radius."""
    repo = tmp_path / "sample-repo"
    _init_git_repo(repo)

    (repo / "app").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "core.py").write_text(
        '"""Core business helpers."""\n\n'
        "def compute_score(x: int) -> int:\n"
        "    return x + 1\n\n"
        "def legacy_helper() -> str:\n"
        '    return "old"\n\n'
        "class Engine:\n"
        "    def run(self, item: str) -> bool:\n"
        "        return bool(item)\n",
        encoding="utf-8",
    )
    # 3 direct hop-1 callers + 2 hop-2 callers = 5 upstream modules -> HIGH blast radius
    for idx in range(1, 4):
        (repo / "app" / f"service_{idx}.py").write_text(
            f'"""Service {idx}."""\nfrom app.core import compute_score\n',
            encoding="utf-8",
        )
    (repo / "app" / "api_a.py").write_text(
        '"""API A."""\nfrom app.service_1 import compute_score\n', encoding="utf-8"
    )
    (repo / "app" / "api_b.py").write_text(
        '"""API B."""\nfrom app.service_2 import compute_score\n', encoding="utf-8"
    )
    (repo / "app" / "api_deep.py").write_text(
        '"""Hop-3 should not be in 2-hop BFS."""\nimport app.api_a\n', encoding="utf-8"
    )

    (repo / "web").mkdir()
    (repo / "web" / "types.ts").write_text(
        "export interface Metrics { count: number }\n", encoding="utf-8"
    )
    (repo / "web" / "view.ts").write_text(
        "import { Metrics } from './types';\n"
        "export function renderCard(m: Metrics): string {\n"
        "  return String(m.count);\n"
        "}\n",
        encoding="utf-8",
    )

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    base_sha = _git(repo, "rev-parse", "HEAD")

    # Modify core.py (sig change, removed & added fn) and view.ts (sig change + export)
    (repo / "app" / "core.py").write_text(
        '"""Core business helpers."""\n\n'
        "def compute_score(x: int, weight: float = 1.0) -> float:\n"
        "    return x * weight\n\n"
        "def added_helper() -> int:\n"
        "    return 42\n\n"
        "class Engine:\n"
        "    def run(self, item: str) -> bool:\n"
        "        return len(item) > 0\n",
        encoding="utf-8",
    )
    (repo / "web" / "view.ts").write_text(
        "import { Metrics } from './types';\n"
        "export function renderCard(m: Metrics, compact: boolean): string {\n"
        "  return compact ? String(m.count) : `Count: ${m.count}`;\n"
        "}\n"
        "export const CARD_VERSION = '2';\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "update signatures")
    head_sha = _git(repo, "rev-parse", "HEAD")

    sdiff = compute_structural_diff(
        repo,
        base_sha=base_sha,
        head_sha=head_sha,
        changed_files=["app/core.py", "web/view.ts"],
    )

    by_name = {(c.file_path, c.symbol_name): c for c in sdiff.symbol_changes}
    assert by_name[("app/core.py", "compute_score")].change_type == "modified"
    assert by_name[("app/core.py", "compute_score")].signature_changed is True
    assert by_name[("app/core.py", "legacy_helper")].change_type == "removed"
    assert by_name[("app/core.py", "legacy_helper")].signature_changed is True
    assert by_name[("app/core.py", "added_helper")].change_type == "added"
    assert by_name[("app/core.py", "Engine.run")].change_type == "modified"
    assert by_name[("app/core.py", "Engine.run")].signature_changed is False

    assert by_name[("web/view.ts", "renderCard")].symbol_kind == "export"
    assert by_name[("web/view.ts", "renderCard")].change_type == "modified"
    assert by_name[("web/view.ts", "renderCard")].signature_changed is True
    assert by_name[("web/view.ts", "CARD_VERSION")].change_type == "added"

    blast = sdiff.blast_radius
    assert blast.direct_modules == ["app.core", "web/view"]
    assert blast.impacted_depth_1 == ["app.service_1", "app.service_2", "app.service_3"]
    assert blast.impacted_depth_2 == ["app.api_a", "app.api_b"]
    assert "app.api_deep" not in blast.impacted_upstream_modules
    assert len(blast.impacted_upstream_modules) == 5
    assert blast.public_signature_changes >= 3
    assert blast.risk_level == "high"


def test_architecture_drift_detection_and_syntax_error_fallback(tmp_path: Path) -> None:
    """Detect upward layer drift edges while degrading safely on broken Python syntax."""
    repo = tmp_path / "fc-drift-repo"
    _init_git_repo(repo)

    (repo / "forgecruise" / "store").mkdir(parents=True)
    (repo / "forgecruise" / "engine").mkdir(parents=True)
    (repo / "forgecruise" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "forgecruise" / "store" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "forgecruise" / "store" / "schema.py").write_text(
        '"""Schema."""\nSCHEMA = "CREATE TABLE x(id INT);"\n', encoding="utf-8"
    )
    (repo / "forgecruise" / "engine" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "forgecruise" / "engine" / "facade.py").write_text(
        '"""Facade."""\nclass WorkflowEngine:\n    pass\n', encoding="utf-8"
    )
    (repo / "forgecruise" / "broken.py").write_text("def invalid(:\n    pass\n", encoding="utf-8")

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    # Introduce illegal upward dependency: L1 store -> L3 engine
    (repo / "forgecruise" / "store" / "schema.py").write_text(
        '"""Schema."""\nfrom forgecruise.engine.facade import WorkflowEngine\nSCHEMA = "x"\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "introduce drift")
    head_sha = _git(repo, "rev-parse", "HEAD")

    snap = build_architecture_snapshot(repo, project_id="demo")
    assert snap.violation_count == 1
    assert any(m.file_path == "forgecruise/broken.py" for m in snap.modules)

    sdiff = compute_structural_diff(
        repo,
        base_sha=base_sha,
        head_sha=head_sha,
        changed_files=["forgecruise/store/schema.py", "forgecruise/broken.py"],
        snapshot=snap,
    )
    assert sdiff.blast_radius.architecture_drift_edges == 1
    assert sdiff.blast_radius.risk_level == "high"
    assert any(
        edge.source == "forgecruise.store.schema"
        and edge.target == "forgecruise.engine.facade"
        and edge.is_architecture_drift
        for edge in sdiff.dependency_changes
    )


def test_real_repo_architecture_snapshot_performance_and_cleanliness() -> None:
    """Snapshot the live ForgeCruise repository quickly with zero architectural violations."""
    t0 = time.perf_counter()
    snap = build_architecture_snapshot(REPO_ROOT, project_id="forgecruise")
    cold_ms = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    snap_warm = build_architecture_snapshot(REPO_ROOT, project_id="forgecruise")
    warm_ms = (time.perf_counter() - t1) * 1000.0

    assert snap.total_modules >= 50
    assert snap.total_loc > 10_000
    assert snap.violation_count == 0
    assert snap.head_sha is not None
    assert snap_warm.total_modules == snap.total_modules
    assert cold_ms < 1500.0, f"Cold architecture snapshot took {cold_ms:.1f}ms"
    assert warm_ms < 500.0, f"Warm architecture snapshot took {warm_ms:.1f}ms (budget < 500ms)"


def test_structural_diff_integration_with_evidence_brief_store_and_harness(tmp_path: Path) -> None:
    """Verify StructuralDiff persists in SQLite, enriches EvidenceBrief/PR, and drives Harness."""
    sdiff = StructuralDiff(
        base_sha="aaaa1111",
        head_sha="bbbb2222",
        symbol_changes=[
            SymbolChange(
                file_path="forgecruise/store/schema.py",
                symbol_name="SCHEMA_SQL",
                symbol_kind="function",
                change_type="modified",
                signature_changed=True,
            )
        ],
        dependency_changes=[
            DependencyEdgeChange(
                source="forgecruise.store.schema",
                target="forgecruise.engine.facade",
                change_type="added",
                is_architecture_drift=True,
            )
        ],
        blast_radius=BlastRadiusSummary(
            risk_level="high",
            direct_modules=["forgecruise.store.schema"],
            impacted_upstream_modules=["forgecruise.engine.base"],
            impacted_depth_1=["forgecruise.engine.base"],
            impacted_depth_2=[],
            public_signature_changes=1,
            new_dependency_edges=1,
            architecture_drift_edges=1,
        ),
    )

    spec = SpecContract(
        id="SPEC-701",
        slug="arch-drift-check",
        title="Validate drift reporting",
        kind=SpecKind.REFACTOR,
        allowed_paths=["forgecruise/store/"],
        body_markdown="## Goal\nCheck architecture drift surfacing.\n",
        file_path=str(tmp_path / "spec.md"),
    )
    run = RunRecord(
        id="run-701",
        spec_id="SPEC-701",
        phase=RunPhase.NEEDS_HUMAN,
        branch_name="fc/SPEC-701-arch-drift-check",
        target_branch="main",
        changed_files=["forgecruise/store/schema.py"],
        started_at=utc_now_iso(),
        updated_at=utc_now_iso(),
    )

    brief = build_evidence_brief(
        spec=spec,
        run=run,
        steps=[],
        findings=[],
        diff_stats=[],
        structural_diff=sdiff,
    )
    assert brief.risk_level == "high"
    audit_kinds = {item.kind for item in brief.risk_audit_items}
    assert "architecture_drift" in audit_kinds
    assert "high_blast_radius" in audit_kinds

    md = render_evidence_brief_markdown(brief, structural_diff=sdiff)
    assert "### Architecture Impact & Blast Radius" in md
    assert "forgecruise.engine.base" in md
    assert "signature changed" in md

    with RuntimeStore(tmp_path / "runtime.db") as store:
        store.create_run(run)
        store.save_run_evidence(run.id, evidence_brief=brief, structural_diff=sdiff)
        detail = store.get_run_detail(run.id)
        assert detail is not None
        assert detail.structural_diff is not None
        assert detail.structural_diff.blast_radius.architecture_drift_edges == 1

        diffs_map = store.list_run_structural_diffs({run.id})
        snap = build_harness_snapshot(
            runs=[run],
            findings=[],
            lessons=[],
            structural_diffs_by_run=diffs_map,
        )
        assert any(s.category == "architecture" for s in snap.suggestions)
