"""Anti-drift integrity guards for ForgeCruise explorer extraction, taxonomy, tours, and traces."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
EXTRACTOR_PATH = REPO_ROOT / "docs-app" / "scripts" / "extract_explorer_data.py"
MODULES_YAML_PATH = REPO_ROOT / "docs" / "zh" / "modules.yaml"

MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
CJK_RE = re.compile(r"[\u4e00-\u9fff]")

LEGACY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("PlanFerry", re.compile(r"PlanFerry", re.IGNORECASE)),
    ("/v1/", re.compile(r"/v1/")),
    ("0.5 Alpha", re.compile(r"0\.5\s*Alpha", re.IGNORECASE)),
    ("policy-v1", re.compile(r"policy-v1", re.IGNORECASE)),
    ("policy-v2", re.compile(r"policy-v2", re.IGNORECASE)),
    ("R01-R18", re.compile(r"\bR(?:0[1-9]|1[0-8])\b")),
    ("T01-T18", re.compile(r"\bT(?:0[1-9]|1[0-8])[ab]?\b")),
    ("S0-S5", re.compile(r"\bS[0-5]\b")),
    ("M1-M8", re.compile(r"\bM[1-8]\b")),
    ("D1-D8", re.compile(r"\bD[1-8]\b")),
    ("C01-C06", re.compile(r"\bC0[1-6]\b")),
]

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("GitHub PAT", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    ("GitHub fine-grained PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}\b")),
    ("OpenAI secret key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9]{32,}\b")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("PEM private key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
]


def _load_extractor_module() -> ModuleType:
    """Dynamically import `docs-app/scripts/extract_explorer_data.py` for in-process assertions."""
    spec = importlib.util.spec_from_file_location("fc_extract_explorer_data", EXTRACTOR_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write_synthetic_tour(
    tour_path: Path,
    *,
    step_code_file: str = "forgecruise/engine.py",
    step_code_symbol: str = "WorkflowEngine.tick",
    step_test_symbol: str = "test_zero_legacy_identifiers_in_code_and_documentation",
    deep_dive_symbol: str = "evaluate_path_boundaries",
    active_nodes: list[str] | None = None,
    active_edges: list[str] | None = None,
    extra_edge_to: str = "node-guard-detail",
) -> None:
    frontmatter: dict[str, Any] = {
        "id": "tour-synthetic-lifecycle",
        "order": 1,
        "title": "合成演练：自主闭环与边界守卫",
        "subtitle": "用于验证双粒度导览 AST 锚点解析与严格失败语义",
        "category": "lifecycle",
        "estimated_minutes": 5,
        "entry_trigger": "forgecruise run once",
        "related_trace_id": "trace-zero-touch-lifecycle",
        "graph": {
            "nodes": [
                {
                    "id": "node-engine",
                    "label": "WorkflowEngine",
                    "module": "forgecruise/engine.py",
                    "group": "domain-control-plane",
                },
                {
                    "id": "node-ui",
                    "label": "SpecsView",
                    "module": "web/src/views/SpecsView.tsx",
                    "group": "domain-observability-harness",
                    "badge": "Read-Only",
                },
            ],
            "edges": [
                {
                    "id": "edge-engine-ui",
                    "from": "node-engine",
                    "to": "node-ui",
                    "label": "WAL + SSE",
                    "kind": "projection",
                }
            ],
        },
        "steps": [
            {
                "id": "step-tick",
                "title": "引擎调度主循环",
                "summary": "认领就绪 Spec 并推进隔离工作树执行。",
                "why": "保持单一控制面真相源与可恢复状态机。",
                "active_nodes": active_nodes if active_nodes is not None else ["node-engine"],
                "active_edges": active_edges if active_edges is not None else ["edge-engine-ui"],
                "boundary_tags": ["control-plane", "read-only-ui"],
                "code_refs": [
                    {
                        "file": step_code_file,
                        "symbol": step_code_symbol,
                        "label": "Engine entrypoint",
                        "context_lines": 2,
                    },
                    {
                        "file": "web/src/views/SpecsView.tsx",
                        "symbol": "SpecsView",
                        "label": "Frontend Live-Ops view",
                    },
                ],
                "test_refs": [
                    {
                        "file": "tests/hygiene/test_repo_hygiene.py",
                        "symbol": step_test_symbol,
                    }
                ],
                "deep_dives": [
                    {
                        "id": "dive-path-boundary",
                        "title": "确定性路径边界守卫细节",
                        "explanation": "提交和建 PR 前检查越界改动与受保护路径。",
                        "extra_nodes": [
                            {
                                "id": "node-guard-detail",
                                "label": "evaluate_path_boundaries",
                                "module": "forgecruise/workspace.py",
                                "group": "domain-sandbox-adapters",
                            }
                        ],
                        "extra_edges": [
                            {
                                "id": "edge-engine-guard",
                                "from": "node-engine",
                                "to": extra_edge_to,
                                "label": "deterministic check",
                                "kind": "guard",
                            }
                        ],
                        "code_refs": [
                            {
                                "file": "forgecruise/workspace.py",
                                "symbol": deep_dive_symbol,
                            }
                        ],
                        "test_refs": [],
                    }
                ],
            }
        ],
    }
    raw_yaml = yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False)
    tour_path.write_text(
        f"---\n{raw_yaml}---\n\n# 合成导览正文\n\n验证双粒度结构。\n", encoding="utf-8"
    )


def test_modules_yaml_covers_all_forgecruise_and_core_web_modules() -> None:
    assert MODULES_YAML_PATH.is_file(), "Missing docs/zh/modules.yaml"
    extractor = _load_extractor_module()
    taxonomy = extractor.load_module_taxonomy(REPO_ROOT)

    domain_ids = {dom.id for dom in taxonomy.domains}
    assert domain_ids == {
        "domain-surface",
        "domain-control-plane",
        "domain-sandbox-adapters",
        "domain-review-isolation",
        "domain-observability-harness",
    }

    cataloged_paths = {entry.path for entry in taxonomy.modules}
    actual_py_modules = {
        p.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
        for p in (REPO_ROOT / "forgecruise").rglob("*.py")
        if p.name != "__init__.py"
    }
    missing_py = sorted(actual_py_modules - cataloged_paths)
    assert not missing_py, f"Python modules missing from docs/zh/modules.yaml: {missing_py}"

    required_web_modules = {
        "web/src/App.tsx",
        "web/src/api/client.ts",
        "web/src/views/SpecsView.tsx",
        "web/src/views/RunsView.tsx",
        "web/src/views/HarnessView.tsx",
        "web/src/components/SpecTable.tsx",
        "web/src/components/StacksDagView.tsx",
        "web/src/components/SpecDrawer.tsx",
    }
    missing_web = sorted(required_web_modules - cataloged_paths)
    assert not missing_web, f"Core web/src modules missing from docs/zh/modules.yaml: {missing_web}"

    for entry in taxonomy.modules:
        assert (REPO_ROOT / entry.path).is_file(), f"Stale path in modules.yaml: {entry.path}"
        assert CJK_RE.search(entry.title_zh), f"Expected Chinese title_zh for {entry.path}"
        assert CJK_RE.search(entry.summary_zh), f"Expected Chinese summary_zh for {entry.path}"
        assert entry.invariants_zh, f"Expected non-empty invariants_zh for {entry.path}"
        assert any(CJK_RE.search(inv) for inv in entry.invariants_zh)


def test_ast_introspection_and_codebase_map_rendering(tmp_path: Path) -> None:
    extractor = _load_extractor_module()
    payload = extractor.extract_explorer_payload(
        repo_root=REPO_ROOT,
        tours_dir=tmp_path / "empty-tours",
        require_tours=False,
        skip_traces=True,
    )

    assert len(payload["domains"]) == 5
    assert payload["stats"]["python_modules"] >= 25
    assert payload["stats"]["web_modules"] >= 10
    assert len(payload["edges"]) > 20
    assert len(payload["models"]) > 20
    assert len(payload["cli_commands"]) >= 25
    assert len(payload["api_routes"]) >= 8
    assert CJK_RE.search(payload["overview_markdown"])
    assert payload["tours"] == []

    # Strictly enforce read-only API invariant on introspected routes
    for route in payload["api_routes"]:
        assert route["method"] == "GET"
        assert route["read_only"] is True
        assert route["path"].startswith("/api/")

    # Config precedence & env overrides reflection
    configs = payload["configs"]
    layers = [layer["layer"] for layer in configs["precedence_layers"]]
    assert layers == ["workspace.yaml", "config.yaml", "local.yaml", "spec.md", "env"]
    schema_names = {item["name"] for item in configs["schemas"]}
    assert {
        "ProjectConfig",
        "WorkspaceConfig",
        "ReviewPolicyConfig",
        "LocalOverridesConfig",
    } <= schema_names
    assert len(configs["env_overrides"]) >= 10

    # `--require-tours` fails deterministically when no tour files exist
    with pytest.raises(extractor.ExplorerExtractionError, match="--require-tours"):
        extractor.extract_explorer_payload(
            repo_root=REPO_ROOT,
            tours_dir=tmp_path / "empty-tours",
            require_tours=True,
            skip_traces=True,
        )

    # Rendered codebase-map.md is deterministic, Chinese, and every relative link resolves
    rendered_md = extractor.render_codebase_map_markdown(payload)
    assert rendered_md == extractor.render_codebase_map_markdown(payload)
    assert CJK_RE.search(rendered_md)
    for dom in payload["domains"]:
        assert dom["id"] in rendered_md

    stripped = FENCED_CODE_RE.sub("", rendered_md)
    links = [m.group(1).strip() for m in MD_LINK_RE.finditer(stripped)]
    assert len(links) >= 40
    docs_zh_dir = REPO_ROOT / "docs" / "zh"
    for target in links:
        if not target or target.startswith(("#", "http://", "https://", "mailto:")):
            continue
        path_part = target.split("#", 1)[0].strip()
        resolved = (docs_zh_dir / path_part).resolve()
        assert resolved.exists(), f"Broken relative link {target!r} in rendered codebase-map.md"


def test_ts_declaration_end_line_handles_inline_param_objects_and_single_line_decls() -> None:
    extractor = _load_extractor_module()
    taxonomy = extractor.load_module_taxonomy(REPO_ROOT)
    _, _, _, symbol_index_by_file = extractor.extract_codebase_ast(taxonomy, REPO_ROOT)

    # Live repo regression: `buildWaterfallSegments` has an inline parameter object type
    # (`fallbackStages: { ... }`) whose closing `},` must not terminate the function range early.
    conv_symbols = symbol_index_by_file["web/src/utils/convergence.ts"]
    waterfall = conv_symbols["buildWaterfallSegments"]
    conv_lines = (
        (REPO_ROOT / "web/src/utils/convergence.ts").read_text(encoding="utf-8").splitlines()
    )
    assert waterfall["end_line"] == len(conv_lines)
    assert waterfall["end_line"] - waterfall["start_line"] >= 50

    anchor = extractor.CodeAnchor(
        file="web/src/utils/convergence.ts",
        symbol="buildWaterfallSegments",
        context_lines=0,
    )
    resolved = extractor.resolve_code_anchor(
        anchor,
        symbol_index_by_file=symbol_index_by_file,
        repo_root=REPO_ROOT,
        context_label="test",
    )
    assert "const primary = steps.filter" in resolved.snippet
    assert 'status: "passed"' in resolved.snippet
    assert resolved.truncated is False

    # Synthetic regression: inline object params, nested callback parens, and single-line const/let
    sample_lines = [
        'export const API_URL = "https://example.com/api";',
        "export let counter = 0; // trailing comment",
        "export function withInlineAndCallback(",
        "  cb: (item: { id: string }) => void,",
        "  opts: {",
        "    retry: number;",
        "  },",
        "): boolean {",
        "  cb({ id: String(opts.retry) });",
        "  return true;",
        "}",
        "export function overloadDecl(x: number): string;",
    ]
    assert extractor._estimate_ts_decl_end_line(sample_lines, 0, "const") == 1
    assert extractor._estimate_ts_decl_end_line(sample_lines, 1, "let") == 2
    assert extractor._estimate_ts_decl_end_line(sample_lines, 2, "function") == 11
    assert extractor._estimate_ts_decl_end_line(sample_lines, 11, "function") == 12


def test_dual_granularity_tour_anchor_resolution_and_failure_guards(tmp_path: Path) -> None:
    extractor = _load_extractor_module()
    taxonomy = extractor.load_module_taxonomy(REPO_ROOT)
    _, _, _, symbol_index_by_file = extractor.extract_codebase_ast(taxonomy, REPO_ROOT)

    # 1. Valid synthetic dual-granularity fixture resolves cleanly
    valid_dir = tmp_path / "valid"
    valid_dir.mkdir()
    _write_synthetic_tour(valid_dir / "01-synthetic.md")
    resolved_tours = extractor.load_and_verify_tours(
        valid_dir,
        symbol_index_by_file=symbol_index_by_file,
        repo_root=REPO_ROOT,
        require_tours=True,
    )
    assert len(resolved_tours) == 1
    tour = resolved_tours[0]
    assert tour["id"] == "tour-synthetic-lifecycle"
    step = tour["steps"][0]
    assert len(step["code_refs"]) == 2
    assert step["code_refs"][0]["language"] == "python"
    assert "def tick(" in step["code_refs"][0]["snippet"]
    assert step["code_refs"][0]["start_line"] <= step["code_refs"][0]["end_line"]
    assert step["code_refs"][1]["language"] == "tsx"
    assert "export function SpecsView" in step["code_refs"][1]["snippet"]
    assert len(step["test_refs"]) == 1
    assert (
        "def test_zero_legacy_identifiers_in_code_and_documentation"
        in (step["test_refs"][0]["snippet"])
    )
    deep_dive = step["deep_dives"][0]
    assert deep_dive["id"] == "dive-path-boundary"
    assert "def evaluate_path_boundaries(" in deep_dive["code_refs"][0]["snippet"]

    # 2. Broken symbol in Level 1 step fails with actionable error
    bad_step_dir = tmp_path / "bad-step"
    bad_step_dir.mkdir()
    _write_synthetic_tour(
        bad_step_dir / "01-bad.md",
        step_code_symbol="WorkflowEngine.nonexistent_method_xyz",
    )
    with pytest.raises(extractor.ExplorerExtractionError, match="nonexistent_method_xyz"):
        extractor.load_and_verify_tours(
            bad_step_dir,
            symbol_index_by_file=symbol_index_by_file,
            repo_root=REPO_ROOT,
        )

    # 3. Broken symbol in Level 2 deep_dive fails with actionable error
    bad_dive_dir = tmp_path / "bad-dive"
    bad_dive_dir.mkdir()
    _write_synthetic_tour(
        bad_dive_dir / "01-bad.md",
        deep_dive_symbol="missing_boundary_helper_xyz",
    )
    with pytest.raises(extractor.ExplorerExtractionError, match="missing_boundary_helper_xyz"):
        extractor.load_and_verify_tours(
            bad_dive_dir,
            symbol_index_by_file=symbol_index_by_file,
            repo_root=REPO_ROOT,
        )

    # 4. Broken test_refs anchor fails deterministically
    bad_test_dir = tmp_path / "bad-test"
    bad_test_dir.mkdir()
    _write_synthetic_tour(
        bad_test_dir / "01-bad.md",
        step_test_symbol="test_does_not_exist_xyz",
    )
    with pytest.raises(extractor.ExplorerExtractionError, match="test_does_not_exist_xyz"):
        extractor.load_and_verify_tours(
            bad_test_dir,
            symbol_index_by_file=symbol_index_by_file,
            repo_root=REPO_ROOT,
        )

    # 5. Unknown graph node in step.active_nodes fails deterministically
    bad_node_dir = tmp_path / "bad-node"
    bad_node_dir.mkdir()
    _write_synthetic_tour(
        bad_node_dir / "01-bad.md",
        active_nodes=["node-unknown-xyz"],
    )
    with pytest.raises(extractor.ExplorerExtractionError, match="node-unknown-xyz"):
        extractor.load_and_verify_tours(
            bad_node_dir,
            symbol_index_by_file=symbol_index_by_file,
            repo_root=REPO_ROOT,
        )

    # 6. Unknown edge target in deep_dive.extra_edges fails deterministically
    bad_edge_dir = tmp_path / "bad-edge"
    bad_edge_dir.mkdir()
    _write_synthetic_tour(
        bad_edge_dir / "01-bad.md",
        extra_edge_to="node-missing-target",
    )
    with pytest.raises(extractor.ExplorerExtractionError, match="node-missing-target"):
        extractor.load_and_verify_tours(
            bad_edge_dir,
            symbol_index_by_file=symbol_index_by_file,
            repo_root=REPO_ROOT,
        )


def test_live_tours_and_codebase_map_sync_integrity() -> None:
    extractor = _load_extractor_module()
    payload = extractor.extract_explorer_payload(
        repo_root=REPO_ROOT,
        require_tours=True,
        skip_traces=True,
    )

    tours = payload["tours"]
    assert len(tours) == 6, f"Expected 6 dual-granularity Chinese tours, found {len(tours)}"
    assert [tour["order"] for tour in tours] == [1, 2, 3, 4, 5, 6]
    assert [tour["id"] for tour in tours] == [
        "tour-01-lifecycle",
        "tour-02-review-poc",
        "tour-03-concurrency",
        "tour-04-multi-project-handoff",
        "tour-05-promotion-stacks",
        "tour-06-console-harness-orca",
    ]

    for tour in tours:
        assert CJK_RE.search(tour["title"]), f"Expected Chinese title in {tour['id']}"
        assert CJK_RE.search(tour["body_markdown"]), f"Expected Chinese body in {tour['id']}"
        steps = tour["steps"]
        assert len(steps) >= 5, f"Tour {tour['id']} must have >= 5 macro steps, got {len(steps)}"
        deep_dives = [dd for step in steps for dd in step["deep_dives"]]
        assert len(deep_dives) >= 2, (
            f"Tour {tour['id']} must have >= 2 expandable deep_dives, got {len(deep_dives)}"
        )
        for step in steps:
            assert step["code_refs"], f"Tour {tour['id']} step {step['id']} missing code_refs"
            for ref in [*step["code_refs"], *step["test_refs"]]:
                assert ref["snippet"].strip(), (
                    f"Empty AST snippet for {ref['file']}::{ref['symbol']}"
                )
                assert ref["start_line"] <= ref["end_line"]
            for dd in step["deep_dives"]:
                assert dd["code_refs"], f"Tour {tour['id']} deep_dive {dd['id']} missing code_refs"
                for ref in [*dd["code_refs"], *dd["test_refs"]]:
                    assert ref["snippet"].strip(), (
                        f"Empty AST snippet for {ref['file']}::{ref['symbol']}"
                    )
                    assert ref["start_line"] <= ref["end_line"]

    # Strict byte-for-byte sync check for auto-generated docs/zh/codebase-map.md
    codebase_map_file = REPO_ROOT / "docs" / "zh" / "codebase-map.md"
    assert codebase_map_file.is_file(), "Missing docs/zh/codebase-map.md"
    expected_md = extractor.render_codebase_map_markdown(payload)
    actual_md = codebase_map_file.read_text(encoding="utf-8")
    assert actual_md == expected_md, (
        "docs/zh/codebase-map.md is out of sync with AST + docs/zh/modules.yaml. "
        "Run `python3 docs-app/scripts/extract_explorer_data.py --sync-codebase-map`."
    )


def test_cli_extraction_golden_traces_determinism_and_hygiene(tmp_path: Path) -> None:
    out1 = tmp_path / "explorer-1.json"
    out2 = tmp_path / "explorer-2.json"

    t0 = time.monotonic()
    subprocess.run(
        [
            sys.executable,
            str(EXTRACTOR_PATH),
            "--require-tours",
            "--check-codebase-map",
            "--out",
            str(out1),
        ],
        cwd=REPO_ROOT,
        check=True,
    )
    elapsed_sec = time.monotonic() - t0
    assert elapsed_sec < 15.0, f"Extractor took too long ({elapsed_sec:.2f}s)"

    subprocess.run(
        [sys.executable, str(EXTRACTOR_PATH), "--require-tours", "--out", str(out2)],
        cwd=REPO_ROOT,
        check=True,
    )

    raw1 = out1.read_text(encoding="utf-8")
    raw2 = out2.read_text(encoding="utf-8")
    assert raw1 == raw2, "Extractor JSON output must be byte-for-byte deterministic across runs"

    # Zero workstation path leaks, zero raw tmp leaks, zero secrets, zero legacy tags
    home_prefix = "/" + "home" + "/"
    assert home_prefix not in raw1, f"Workstation path {home_prefix!r} leaked into explorer JSON"
    assert "/tmp/fc-explorer-" not in raw1, "Temporary workspace path leaked into explorer JSON"
    for label, pattern in SECRET_PATTERNS:
        assert pattern.search(raw1) is None, f"Potential secret {label} leaked into explorer JSON"
    for label, pattern in LEGACY_PATTERNS:
        found = pattern.search(raw1)
        assert found is None, (
            f"Legacy identifier {label} ({found.group(0)!r}) found in explorer JSON"
        )

    # Also scan docs/zh/modules.yaml, docs/zh/tours/*.md, and extractor script for legacy tags
    for tracked_file in (
        MODULES_YAML_PATH,
        EXTRACTOR_PATH,
        *sorted((REPO_ROOT / "docs" / "zh" / "tours").glob("*.md")),
    ):
        content = tracked_file.read_text(encoding="utf-8")
        assert home_prefix not in content, f"Workstation path leaked in {tracked_file.name}"
        for label, pattern in LEGACY_PATTERNS:
            found = pattern.search(content)
            assert found is None, (
                f"Legacy identifier {label} ({found.group(0)!r}) found in {tracked_file.name}"
            )

    data = json.loads(raw1)
    assert len(data["tours"]) == 6
    expected_top_keys = {
        "schema_version",
        "stats",
        "domains",
        "modules",
        "edges",
        "models",
        "configs",
        "cli_commands",
        "api_routes",
        "overview_markdown",
        "tours",
        "traces",
    }
    assert expected_top_keys <= set(data.keys())

    traces_by_id = {tr["id"]: tr for tr in data["traces"]}
    assert list(traces_by_id.keys()) == [
        "trace-zero-touch-lifecycle",
        "trace-review-convergence-poc",
        "trace-concurrent-merge-queue",
        "trace-human-gates",
    ]

    # Epistemic Reviewer Isolation across ALL traces: review steps never receive injected lessons
    for trace in data["traces"]:
        assert trace["runs"], f"Expected non-empty runs in {trace['id']}"
        assert trace["timeline_steps"], f"Expected non-empty timeline_steps in {trace['id']}"
        assert trace["events"], f"Expected non-empty events in {trace['id']}"
        for step in trace["timeline_steps"]:
            if step["kind"] == "review":
                assert step["lessons_injected"] == [], (
                    f"Epistemic isolation violated in {trace['id']} step {step['id']}"
                )

    # Trace 1: zero-touch lifecycle with coding lesson injection + isolated review + merge/archive
    t1 = traces_by_id["trace-zero-touch-lifecycle"]
    assert len(t1["runs"]) == 1
    assert t1["runs"][0]["phase"] == "merged"
    coding_steps_t1 = [s for s in t1["timeline_steps"] if s["kind"] == "coding"]
    assert coding_steps_t1 and coding_steps_t1[0]["lessons_injected"] == ["LES-001"]
    assert t1["spec_gates"][0]["archived"] is True

    # Trace 2: Skeptic refutation + ephemeral PoC confirmation + Round 1 Auto-Fix convergence
    t2 = traces_by_id["trace-review-convergence-poc"]
    assert len(t2["runs"]) == 1
    assert t2["runs"][0]["phase"] == "merged"
    assert t2["runs"][0]["autofix_round"] == 1
    dispositions = {f["disposition"] for f in t2["review_findings"]}
    assert "refuted_by_verifier" in dispositions
    assert "confirmed_by_poc" in dispositions
    poc_confirmed = [f for f in t2["review_findings"] if f["poc_status"] == "confirmed"]
    assert len(poc_confirmed) == 1
    assert "assert -1 == 5" in poc_confirmed[0]["poc_test_excerpt"]

    # Trace 3: 3 concurrent specs + path_overlap_policy defer + serialized Merge Queue
    t3 = traces_by_id["trace-concurrent-merge-queue"]
    assert len(t3["runs"]) == 3
    assert all(r["phase"] == "merged" for r in t3["runs"])
    deferred_events = [e for e in t3["events"] if e["event_type"] == "scheduler.deferred"]
    assert deferred_events, "Expected real scheduler.deferred event for path overlap"
    assert any(e["spec_id"] == "FIX-002" for e in deferred_events)
    runs_t3 = {r["spec_id"]: r for r in t3["runs"]}
    # FIX-001 and FIX-003 genuinely overlap in Wave 1; deferred FIX-002 starts strictly after
    assert max(runs_t3["FIX-001"]["offset_ms"], runs_t3["FIX-003"]["offset_ms"]) < min(
        runs_t3["FIX-001"]["end_offset_ms"], runs_t3["FIX-003"]["end_offset_ms"]
    )
    assert runs_t3["FIX-002"]["offset_ms"] > runs_t3["FIX-001"]["end_offset_ms"]
    start_001 = next(
        e for e in t3["events"] if e["spec_id"] == "FIX-001" and e["event_type"] == "run.started"
    )
    merged_003 = next(
        e for e in t3["events"] if e["spec_id"] == "FIX-003" and e["event_type"] == "run.merged"
    )
    assert start_001["seq"] < merged_003["seq"]

    # Every trace's final event reaches total_duration_ms and covers every timeline step
    for trace in data["traces"]:
        assert trace.get("timing_mode") == "synthetic_causal"
        max_step_end = max(s["end_offset_ms"] for s in trace["timeline_steps"])
        assert trace["total_duration_ms"] == max_step_end
        assert trace["events"][-1]["offset_ms"] == trace["total_duration_ms"]

    # Policy Lab AST anchors extracted verbatim from real source & unit test files
    policy_anchors = data.get("policy_anchors", {})
    assert set(policy_anchors.keys()) == {"gates", "poc", "epistemic", "concurrency"}
    for pid, pair in policy_anchors.items():
        for role in ("impl", "test"):
            anchor = pair[role]
            assert anchor["snippet"].strip(), f"Empty policy anchor snippet for {pid}.{role}"
            assert anchor["start_line"] >= 1 and anchor["end_line"] >= anchor["start_line"]
    assert "path_globs" in policy_anchors["epistemic"]["impl"]["snippet"]
    assert "_POC_INCONCLUSIVE_MARKER_RE" in policy_anchors["poc"]["impl"]["snippet"]

    # Trace 4: all 4 high-leverage `Needs You` gates with real `suggested_cli` commands
    t4 = traces_by_id["trace-human-gates"]
    gates_by_name = {g["active_gate"]: g for g in t4["spec_gates"] if g["active_gate"]}
    assert set(gates_by_name.keys()) == {
        "spec_review_required",
        "path_boundary_violation",
        "circuit_breaker_tripped",
        "awaiting_pr_approval",
    }
    for gate_name, gate_info in gates_by_name.items():
        assert gate_info["suggested_cli"], f"Missing suggested_cli for gate {gate_name}"
        assert gate_info["suggested_cli"].startswith("forgecruise ")


def test_trace_git_initialization_isolated_from_caller_git_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_init_trace_repo` must ignore caller GIT_DIR / GIT_WORK_TREE / GIT_INDEX_FILE."""
    outer = tmp_path / "outer-repo"
    outer.mkdir()
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "init", "-b", "main"],
        cwd=outer,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "config", "user.name", "Outer User"],
        cwd=outer,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "config", "user.email", "outer@test"],
        cwd=outer,
        check=True,
        capture_output=True,
    )
    (outer / "outer.txt").write_text("outer\n", encoding="utf-8")
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "add", "outer.txt"],
        cwd=outer,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "commit", "-m", "outer init"],
        cwd=outer,
        check=True,
        capture_output=True,
    )
    outer_head_before = subprocess.run(
        ["/usr/bin/git", "rev-parse", "HEAD"],
        cwd=outer,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    outer_user_before = subprocess.run(
        ["/usr/bin/git", "config", "--local", "user.name"],
        cwd=outer,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    # Poison caller environment with outer repo Git targeting variables
    monkeypatch.setenv("GIT_DIR", str(outer / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(outer))
    monkeypatch.setenv("GIT_INDEX_FILE", str(outer / ".git" / "index"))

    extractor = _load_extractor_module()
    inner = tmp_path / "inner-trace" / "repo"
    extractor._init_trace_repo(inner, branches=["feat/isolated"])

    outer_head_after = subprocess.run(
        ["/usr/bin/git", "rev-parse", "HEAD"],
        cwd=outer,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    outer_user_after = subprocess.run(
        ["/usr/bin/git", "config", "--local", "user.name"],
        cwd=outer,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    outer_status = subprocess.run(
        ["/usr/bin/git", "status", "--short"],
        cwd=outer,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert outer_head_after == outer_head_before
    assert outer_user_after == outer_user_before == "Outer User"
    assert outer_status == ""
    assert (inner / ".git").is_dir()
