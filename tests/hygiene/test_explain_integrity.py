"""Integrity, anti-drift, cognitive budget, and Truth Matrix tests for explainability v2."""

from __future__ import annotations

import copy
import importlib.util
import inspect
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from forgecruise.config import ProjectConfig
from forgecruise.models import (
    CommandExecutionResult,
    FindingSeverity,
    PocInconclusivePolicy,
    PocProposal,
    ReviewFinding,
    ReviewRequest,
)
from forgecruise.ports import AgentRunner
from forgecruise.review import apply_poc_outcome, classify_poc_execution
from forgecruise.workspace import evaluate_path_boundaries, paths_may_overlap

REPO_ROOT = Path(__file__).resolve().parents[2]
BUILD_SCRIPT = REPO_ROOT / "scripts" / "build_explain.py"


def _load_build_explain() -> ModuleType:
    module_name = "_forgecruise_build_explain_test_mod"
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(module_name, BUILD_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _minimal_model_yaml(ast_hash: str) -> str:
    return f"""schema_version: "2.0"
meta:
  title_zh: "测试架构视图"
  tagline_zh: "最小合成测试模型"
  l0_intro_zh: "这是一个用于验证防漂移门禁的最小合成架构模型。"
layers:
  - id: core
    order: 1
    name_zh: "核心层"
    subtitle_zh: "最小单层"
    tone: indigo
    description_zh: "用于单元测试的最小核心层。"
l0_loop:
  nodes:
    - id: n1
      order: 1
      label_zh: "入口"
      short_zh: "触发"
      layer: core
      component_id: comp-core
    - id: n2
      order: 2
      label_zh: "校验"
      short_zh: "守卫"
      layer: core
      component_id: comp-core
  edges:
    - id: e1
      from: n1
      to: n2
      label_zh: "校验"
      kind: normal
  scenarios:
    - id: sc-ok
      label_zh: "正常路径"
      tone: emerald
      verdict_zh: "全部通过"
      risk_note_zh: "无越界。"
      active_nodes: [n1, n2]
      active_edges: [e1]
      storyboard_id: sb-main
storyboards:
  - id: sb-main
    order: 1
    title_zh: "主流程"
    question_zh: "最小守卫如何拦截非法输入？"
    related_components: [comp-core]
    nodes:
      - id: s1
        col: 0
        row: 0
        label_zh: "开始"
        kind: process
      - id: s2
        col: 1
        row: 0
        label_zh: "结束"
        kind: terminal
    edges:
      - from: s1
        to: s2
        label_zh: "通过"
        kind: normal
    steps:
      - title_zh: "执行校验"
        input_zh: "待检输入值"
        decision_zh: "调用 guard_value 判定"
        happy_zh: "校验通过放行"
        risk_zh: "非法输入被拒绝"
        highlight_nodes: [s1, s2]
components:
  - id: comp-core
    layer: core
    name_zh: "核心守卫"
    one_liner: "负责最小守卫校验。"
    anti_goal: "不做网络 IO。"
    truth_sources: ["forgecruise/core.py"]
    invariants: ["必须确定性返回布尔值"]
    failure_modes:
      - trigger: "输入非法"
        blast_radius: "仅单次调用"
        guardrail: "立即拒绝"
        recovery_cli: "pytest -q"
    files:
      - forgecruise/core.py
      - web/src/main.tsx
    code_bindings:
      - file: forgecruise/core.py
        symbols: ["guard_value"]
        ast_hash: "{ast_hash}"
    test_bindings:
      - tests/test_core.py::test_guard_value
"""


def test_explain_build_check_cli_exits_zero() -> None:
    proc = subprocess.run(
        [sys.executable, str(BUILD_SCRIPT), "--check"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"build_explain.py --check failed:\n{proc.stdout}\n{proc.stderr}"
    assert "OK:" in proc.stdout


def test_explain_cognitive_budgets_and_engine_decomposition() -> None:
    be = _load_build_explain()
    ir, _ = be.compile_ir(REPO_ROOT, strict_hashes=True)

    budgets = ir["budgets"]
    assert budgets["l0_nodes"] <= be.MAX_L0_NODES
    assert budgets["l0_intro_cjk"] <= be.MAX_L0_INTRO_CJK
    assert budgets["max_storyboard_nodes"] <= be.MAX_L1_STORYBOARD_NODES
    assert budgets["tooling_loc"] <= be.MAX_TOOLING_LOC
    assert budgets["model_loc"] <= be.MAX_MODEL_LOC

    comp_ids = {c["id"] for c in ir["components"]}
    expected_engine_blocks = {
        "engine-claim-gates",
        "engine-dispatch-loop",
        "engine-converge-merge",
        "engine-promotion-stacks",
    }
    assert expected_engine_blocks <= comp_ids
    for block_id in expected_engine_blocks:
        comp = next(c for c in ir["components"] if c["id"] == block_id)
        file_paths = [f["path"] for f in comp["files"]]
        assert "forgecruise/engine.py" in file_paths
        assert comp["code_bindings"], f"Expected AST bindings on {block_id}"


def test_ast_staleness_ignores_docstrings_and_catches_logic_edits(tmp_path: Path) -> None:
    be = _load_build_explain()
    py_file = tmp_path / "sample.py"
    py_file.write_text(
        'def guard(x: int) -> bool:\n    """Original docstring."""\n    return x > 0\n',
        encoding="utf-8",
    )
    h_initial, info_initial = be.compute_binding_hash(tmp_path, "sample.py", ["guard"], {})
    assert info_initial[0]["symbol"] == "guard"

    # Docstring, comment, and whitespace edits must NOT churn the AST hash.
    py_file.write_text(
        'def guard(x: int) -> bool:\n    """Rewritten docstring with extra notes."""\n'
        "    # harmless comment\n\n    return x > 0\n",
        encoding="utf-8",
    )
    h_doc_only, _ = be.compute_binding_hash(tmp_path, "sample.py", ["guard"], {})
    assert h_doc_only == h_initial

    # Actual logic change under the same symbol name MUST invalidate the AST hash.
    py_file.write_text(
        'def guard(x: int) -> bool:\n    """Rewritten docstring."""\n    return x >= 0\n',
        encoding="utf-8",
    )
    h_logic_changed, _ = be.compute_binding_hash(tmp_path, "sample.py", ["guard"], {})
    assert h_logic_changed != h_initial

    # TypeScript export hashing ignores comments/formatting and catches logic edits.
    ts_file = tmp_path / "sample.ts"
    ts_file.write_text(
        "export function formatGate(name: string) {\n  return name.trim();\n}\n",
        encoding="utf-8",
    )
    ts_h1, _ = be.compute_binding_hash(tmp_path, "sample.ts", ["formatGate"], {})
    ts_file.write_text(
        "export function formatGate(name: string) {\n  // comment\n  return name.trim();\n}\n",
        encoding="utf-8",
    )
    ts_h2, _ = be.compute_binding_hash(tmp_path, "sample.ts", ["formatGate"], {})
    assert ts_h2 == ts_h1
    ts_file.write_text(
        "export function formatGate(name: string) {\n  return name.toUpperCase();\n}\n",
        encoding="utf-8",
    )
    ts_h3, _ = be.compute_binding_hash(tmp_path, "sample.ts", ["formatGate"], {})
    assert ts_h3 != ts_h1


def test_compile_ir_enforces_staleness_and_full_file_coverage(tmp_path: Path) -> None:
    be = _load_build_explain()
    (tmp_path / "forgecruise").mkdir(parents=True)
    (tmp_path / "web" / "src").mkdir(parents=True)
    (tmp_path / "tests").mkdir(parents=True)
    (tmp_path / "docs" / "explain").mkdir(parents=True)
    (tmp_path / "scripts").mkdir(parents=True)

    core_py = tmp_path / "forgecruise" / "core.py"
    core_py.write_text("def guard_value(x: int) -> bool:\n    return x > 0\n", encoding="utf-8")
    (tmp_path / "web" / "src" / "main.tsx").write_text(
        "export function App() { return null; }\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "test_core.py").write_text(
        "def test_guard_value() -> None:\n    assert True\n", encoding="utf-8"
    )
    (tmp_path / "scripts" / "build_explain.py").write_text("# stub\n", encoding="utf-8")
    (tmp_path / "scripts" / "showcase_template.html").write_text("<html/>\n", encoding="utf-8")

    live_hash, _ = be.compute_binding_hash(tmp_path, "forgecruise/core.py", ["guard_value"], {})
    model_path = tmp_path / "docs" / "explain" / "model.yaml"
    model_path.write_text(_minimal_model_yaml(live_hash), encoding="utf-8")

    ir, _ = be.compile_ir(tmp_path, strict_hashes=True)
    assert ir["stats"]["logical_components"] == 1

    # Logic edit without refreshing model.yaml triggers AST staleness gate.
    core_py.write_text("def guard_value(x: int) -> bool:\n    return x >= 1\n", encoding="utf-8")
    with pytest.raises(be.ExplainBuildError, match="AST staleness detected"):
        be.compile_ir(tmp_path, strict_hashes=True)

    # Unmapped Python module triggers 100% coverage gate.
    (tmp_path / "forgecruise" / "orphan.py").write_text("VALUE = 1\n", encoding="utf-8")
    with pytest.raises(be.ExplainBuildError, match="Uncovered modules"):
        be.compile_ir(tmp_path, strict_hashes=False)


def test_python_truth_matrix_matches_live_control_plane_functions() -> None:
    ir = json.loads(
        (REPO_ROOT / "docs" / "explain" / "architecture.ir.json").read_text(encoding="utf-8")
    )
    truth = ir["truth_matrix"]
    suites = {s["id"]: s for s in truth["suites"]}
    assert set(suites) == {
        "gates_and_paths",
        "poc_verdicts",
        "epistemic_isolation",
        "concurrency_overlap",
    }

    # 1. Path boundary & protected branch parity.
    default_cfg = ProjectConfig()
    for row in suites["gates_and_paths"]["rows"]:
        inp = row["inputs"]
        result = evaluate_path_boundaries(
            changed_files=inp["changed_files"],
            protected_paths=default_cfg.protected_paths,
            allowed_paths=inp["allowed_paths"],
            authorized_protected_paths=inp["authorized_protected_paths"],
        )
        assert row["boundary_passed"] == result.passed
        assert row["outside_allowed"] == result.outside_allowed
        assert row["unauthorized_protected"] == result.unauthorized_protected
        assert inp["protected_branch"] == default_cfg.is_protected_branch(inp["target_branch"])

    # 2. PoC classification & disposition parity.
    finding = ReviewFinding(
        id="F-1",
        run_id="run-1",
        round_num=0,
        severity=FindingSeverity.BLOCKER,
        category="correctness",
        file_path="forgecruise/engine.py",
        line=42,
        title="Potential stale merge race",
    )
    proposal = PocProposal(
        finding_id="F-1",
        repro_possible=True,
        rel_test_path="tests/poc_repro.py",
        test_code="def test_repro(): assert False",
    )
    for row in suites["poc_verdicts"]["rows"]:
        exec_res = CommandExecutionResult(
            command="pytest poc.py",
            exit_code=row["exit_code"],
            stdout=row["stdout_sample"],
            stderr=row["stderr_sample"],
        )
        inc_pol = PocInconclusivePolicy(row["inconclusive_policy"])
        classification = classify_poc_execution(exec_res)
        updated = apply_poc_outcome(
            finding, proposal=proposal, exec_result=exec_res, inconclusive_policy=inc_pol
        )
        assert row["classification"] == classification
        assert row["final_severity"] == updated.severity.value
        assert row["disposition"] == updated.disposition.value
        assert row["blocks_merge"] == updated.severity.blocks_merge

    # 3. Epistemic isolation audit parity.
    assert truth["epistemic_audit"]["review_request_has_lessons"] is False
    assert "lessons" not in ReviewRequest.model_fields
    assert "lessons" not in inspect.signature(AgentRunner.run_review).parameters

    # 4. Concurrency overlap parity.
    for row in suites["concurrency_overlap"]["rows"]:
        assert row["overlaps"] == paths_may_overlap(row["paths_a"], row["paths_b"])

    # 5. Live FastAPI surface must be 100% read-only GET.
    assert ir["surface_audit"]["all_api_readonly"] is True
    assert all(r["methods"] == ["GET"] for r in ir["surface_audit"]["api_routes"])


def test_rasoi_structural_diff_detects_architecture_and_verdict_drift() -> None:
    be = _load_build_explain()
    base_ir: dict[str, Any] = json.loads(
        (REPO_ROOT / "docs" / "explain" / "architecture.ir.json").read_text(encoding="utf-8")
    )
    same = be.compute_structural_diff(base_ir, base_ir)
    assert same["has_changes"] is False

    head_ir = copy.deepcopy(base_ir)
    head_ir["components"][0]["code_bindings"][0]["ast_hash"] = "sha256:0000000000000000"
    head_ir["components"][0]["invariants"].append("新增测试不变量")
    head_ir["components"].append({"id": "new-subsys", "name_zh": "新子系统"})
    head_ir["truth_matrix"]["suites"][0]["rows"][0]["verdict"] = "needs_human:changed"

    diff = be.compute_structural_diff(base_ir, head_ir)
    assert diff["has_changes"] is True
    assert diff["added_components"] == ["new-subsys"]
    assert len(diff["modified_components"]) == 1
    assert diff["modified_components"][0]["invariants_changed"] is True
    assert diff["modified_components"][0]["drifted_files"]
    assert len(diff["truth_verdict_changes"]) == 1

    md = be.render_structural_diff_markdown(diff, "origin/master")
    assert "新增逻辑子系统" in md
    assert "AST 逻辑变更" in md
    assert "高风险审查点" in md
