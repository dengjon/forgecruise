#!/usr/bin/env python3
"""Deterministic ForgeCruise codebase explainability compiler, verifier, and structural diff tool.

Pipeline: docs/explain/model.yaml + live AST + real Python control-plane functions
  -> docs/explain/architecture.ir.json
  -> docs/showcase.html          (zero-external-URL, zero-code-first L0-L3 explorer)
  -> docs/zh/codebase-map.md     (auto-synced Chinese architecture & module map)
"""

from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import inspect
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fastapi.routing import APIRoute  # noqa: E402
from forgecruise.api.app import create_app  # noqa: E402
from forgecruise.cli.main import app as cli_app  # noqa: E402
from forgecruise.config import ProjectConfig, ReviewPolicyConfig, save_config  # noqa: E402
from forgecruise.harness.lessons import FilesystemLessonStore, LessonInjector  # noqa: E402
from forgecruise.models import (  # noqa: E402
    CommandExecutionResult,
    FindingSeverity,
    Lesson,
    LessonStatus,
    PocGateMode,
    PocInconclusivePolicy,
    PocProposal,
    ReviewFinding,
    ReviewRequest,
    SpecContract,
    SpecFrontmatter,
    SpecKind,
)
from forgecruise.ports import AgentRunner  # noqa: E402
from forgecruise.review import (  # noqa: E402
    apply_poc_outcome,
    classify_poc_execution,
    select_poc_eligible_findings,
)
from forgecruise.store import RuntimeStore  # noqa: E402
from forgecruise.workspace import evaluate_path_boundaries, paths_may_overlap  # noqa: E402
from pydantic import BaseModel, ConfigDict, Field, ValidationError  # noqa: E402

MODEL_YAML_REL = Path("docs/explain/model.yaml")
IR_JSON_REL = Path("docs/explain/architecture.ir.json")
SHOWCASE_HTML_REL = Path("docs/showcase.html")
CODEBASE_MAP_REL = Path("docs/zh/codebase-map.md")
TEMPLATE_HTML_REL = Path("scripts/showcase_template.html")

MAX_TOOLING_LOC = 2500
MAX_MODEL_LOC = 1200
MAX_SHOWCASE_BYTES = 250 * 1024
MAX_L0_NODES = 7
MAX_L0_INTRO_CJK = 250
MAX_L1_STORYBOARD_NODES = 10

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
TS_EXPORT_RE = re.compile(
    r"^export\s+(?:default\s+)?(?:async\s+)?"
    r"(?:function|const|let|class|interface|type|enum)\s+([A-Za-z_$][A-Za-z0-9_$]*)"
)


class ExplainBuildError(RuntimeError):
    """Raised when architecture explainability invariants or sync checks fail."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class MetaSpec(_Strict):
    title_zh: str = Field(min_length=1)
    tagline_zh: str = Field(min_length=1)
    l0_intro_zh: str = Field(min_length=1)


class LayerSpec(_Strict):
    id: str = Field(min_length=1)
    order: int = Field(ge=1)
    name_zh: str = Field(min_length=1)
    subtitle_zh: str = Field(min_length=1)
    tone: str = Field(min_length=1)
    description_zh: str = Field(min_length=1)


class L0NodeSpec(_Strict):
    id: str = Field(min_length=1)
    order: int = Field(ge=1)
    label_zh: str = Field(min_length=1)
    short_zh: str = Field(min_length=1)
    layer: str = Field(min_length=1)
    component_id: str = Field(min_length=1)


class L0EdgeSpec(_Strict):
    id: str = Field(min_length=1)
    from_node: str = Field(alias="from", min_length=1)
    to: str = Field(min_length=1)
    label_zh: str = Field(min_length=1)
    kind: str = Field(min_length=1)


class L0ScenarioSpec(_Strict):
    id: str = Field(min_length=1)
    label_zh: str = Field(min_length=1)
    tone: str = Field(min_length=1)
    verdict_zh: str = Field(min_length=1)
    risk_note_zh: str = Field(min_length=1)
    active_nodes: list[str] = Field(min_length=1)
    active_edges: list[str] = Field(min_length=1)
    storyboard_id: str = Field(min_length=1)


class L0LoopSpec(_Strict):
    nodes: list[L0NodeSpec] = Field(min_length=1)
    edges: list[L0EdgeSpec] = Field(min_length=1)
    scenarios: list[L0ScenarioSpec] = Field(min_length=1)


class StoryboardNodeSpec(_Strict):
    id: str = Field(min_length=1)
    col: int = Field(ge=0)
    row: int = Field(ge=0)
    label_zh: str = Field(min_length=1)
    kind: str = Field(min_length=1)


class StoryboardEdgeSpec(_Strict):
    from_node: str = Field(alias="from", min_length=1)
    to: str = Field(min_length=1)
    label_zh: str = Field(min_length=1)
    kind: str = Field(min_length=1)


class StoryboardStepSpec(_Strict):
    title_zh: str = Field(min_length=1)
    input_zh: str = Field(min_length=1)
    decision_zh: str = Field(min_length=1)
    happy_zh: str = Field(min_length=1)
    risk_zh: str = Field(min_length=1)
    highlight_nodes: list[str] = Field(min_length=1)


class StoryboardSpec(_Strict):
    id: str = Field(min_length=1)
    order: int = Field(ge=1)
    title_zh: str = Field(min_length=1)
    question_zh: str = Field(min_length=1)
    related_components: list[str] = Field(min_length=1)
    nodes: list[StoryboardNodeSpec] = Field(min_length=1)
    edges: list[StoryboardEdgeSpec] = Field(min_length=1)
    steps: list[StoryboardStepSpec] = Field(min_length=1)


class FailureModeSpec(_Strict):
    trigger: str = Field(min_length=1)
    blast_radius: str = Field(min_length=1)
    guardrail: str = Field(min_length=1)
    recovery_cli: str = Field(min_length=1)


class CodeBindingSpec(_Strict):
    file: str = Field(min_length=1)
    symbols: list[str] = Field(min_length=1)
    ast_hash: str | None = None


class ComponentSpec(_Strict):
    id: str = Field(min_length=1)
    layer: str = Field(min_length=1)
    name_zh: str = Field(min_length=1)
    one_liner: str = Field(min_length=1)
    anti_goal: str = Field(min_length=1)
    truth_sources: list[str] = Field(min_length=1)
    invariants: list[str] = Field(min_length=1)
    failure_modes: list[FailureModeSpec] = Field(min_length=1)
    files: list[str] = Field(min_length=1)
    code_bindings: list[CodeBindingSpec] = Field(min_length=1)
    test_bindings: list[str] = Field(min_length=1)


class ArchitectureModel(_Strict):
    schema_version: str = Field(min_length=1)
    meta: MetaSpec
    layers: list[LayerSpec] = Field(min_length=1)
    l0_loop: L0LoopSpec
    storyboards: list[StoryboardSpec] = Field(min_length=1)
    components: list[ComponentSpec] = Field(min_length=1)


# ---------------------------------------------------------------------------
# AST Normalization & Staleness Hashing
# ---------------------------------------------------------------------------


def _strip_docstring_stmt(body: list[ast.stmt]) -> list[ast.stmt]:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


def _normalize_python_node(node: ast.AST) -> ast.AST:
    cloned = copy.deepcopy(node)
    for sub in ast.walk(cloned):
        if isinstance(sub, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
            sub.body = _strip_docstring_stmt(sub.body)
    return cloned


def _format_python_sig(node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    if isinstance(node, ast.ClassDef):
        bases = ", ".join(ast.unparse(b) for b in node.bases)
        return f"class {node.name}({bases}):" if bases else f"class {node.name}:"
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    ret = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    return re.sub(r"\s+", " ", f"{prefix} {node.name}({ast.unparse(node.args)}){ret}:").strip()


def _index_python_symbols(file_path: Path) -> dict[str, dict[str, Any]]:
    tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=file_path.as_posix())
    index: dict[str, dict[str, Any]] = {}

    def _add(
        name: str, kind: str, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
    ) -> None:
        index[name] = {
            "symbol": name,
            "kind": kind,
            "start_line": node.lineno,
            "end_line": node.end_lineno or node.lineno,
            "signature": _format_python_sig(node),
            "ast_dump": ast.dump(_normalize_python_node(node), include_attributes=False),
        }

    for stmt in tree.body:
        if isinstance(stmt, ast.ClassDef):
            _add(stmt.name, "class", stmt)
            for member in stmt.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    _add(f"{stmt.name}.{member.name}", "method", member)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _add(stmt.name, "function", stmt)
    return index


def _index_ts_symbols(file_path: Path) -> dict[str, dict[str, Any]]:
    lines = file_path.read_text(encoding="utf-8").splitlines()
    index: dict[str, dict[str, Any]] = {}
    for idx, line in enumerate(lines):
        match = TS_EXPORT_RE.match(line)
        if not match:
            continue
        name = match.group(1)
        cleaned = re.sub(r"\s+", " ", re.sub(r"//.*", "", "\n".join(lines[idx : idx + 80]))).strip()
        index[name] = {
            "symbol": name,
            "kind": "export",
            "start_line": idx + 1,
            "end_line": idx + 1,
            "signature": line.strip(),
            "ast_dump": cleaned,
        }
    return index


def compute_binding_hash(
    repo_root: Path,
    rel_file: str,
    symbols: list[str],
    cache: dict[str, dict[str, dict[str, Any]]],
) -> tuple[str, list[dict[str, Any]]]:
    abs_file = repo_root / rel_file
    if not abs_file.is_file():
        raise ExplainBuildError(f"Code binding references missing file: {rel_file}")
    if rel_file not in cache:
        cache[rel_file] = (
            _index_python_symbols(abs_file)
            if rel_file.endswith(".py")
            else _index_ts_symbols(abs_file)
        )
    sym_map = cache[rel_file]
    hasher = hashlib.sha256()
    resolved: list[dict[str, Any]] = []
    for sym in symbols:
        if sym not in sym_map:
            raise ExplainBuildError(f"Symbol {sym!r} not found in {rel_file}")
        entry = sym_map[sym]
        hasher.update(f"{rel_file}::{sym}::{entry['ast_dump']}\n".encode())
        resolved.append(
            {k: entry[k] for k in ("symbol", "kind", "start_line", "end_line", "signature")}
            | {"file": rel_file}
        )
    return f"sha256:{hasher.hexdigest()[:16]}", resolved


# ---------------------------------------------------------------------------
# Real Python Control-Plane Truth Matrix (Zero Duplicated JS Logic)
# ---------------------------------------------------------------------------


def build_python_truth_matrix() -> dict[str, Any]:
    """Execute real Python control-plane pure functions to produce verified truth tables."""
    cfg = ProjectConfig(
        protected_branches=["main", "master", "release/*"],
        protected_paths=["tests/", ".github/", ".forgecruise/"],
    )

    gate_specs = [
        (
            "gate-feat-unapproved",
            "新特性未审批前置拦截",
            SpecKind.FEAT,
            False,
            "main",
            ["forgecruise/"],
            [],
            ["forgecruise/engine.py"],
            False,
        ),
        (
            "gate-zero-touch-fix",
            "非保护分支常规修复零打扰闭环",
            SpecKind.FIX,
            False,
            "feat/stream",
            ["forgecruise/"],
            [],
            ["forgecruise/engine.py"],
            False,
        ),
        (
            "gate-dotdir-blocked",
            "偷改点目录 .github/workflows 被硬拦截",
            SpecKind.FIX,
            True,
            "feat/stream",
            ["forgecruise/"],
            [],
            [".github/workflows/ci.yml"],
            False,
        ),
        (
            "gate-tests-blocked",
            "未经授权修改 tests/ 被硬拦截",
            SpecKind.FIX,
            True,
            "feat/stream",
            ["forgecruise/"],
            [],
            ["forgecruise/engine.py", "tests/unit/test_path_guards.py"],
            False,
        ),
        (
            "gate-tests-authorized",
            "显式授权 tests/ 且范围合规放行",
            SpecKind.FIX,
            True,
            "feat/stream",
            ["forgecruise/", "tests/"],
            ["tests/"],
            ["forgecruise/engine.py", "tests/unit/test_path_guards.py"],
            False,
        ),
        (
            "gate-outside-allowed",
            "触碰 allowed_paths 之外模块被拦截",
            SpecKind.FIX,
            True,
            "feat/stream",
            ["forgecruise/review.py"],
            [],
            ["forgecruise/review.py", "forgecruise/store.py"],
            False,
        ),
        (
            "gate-circuit-breaker",
            "自动修复达到上限触发熔断",
            SpecKind.FIX,
            True,
            "feat/stream",
            ["forgecruise/"],
            [],
            ["forgecruise/engine.py"],
            True,
        ),
        (
            "gate-main-pr-approval",
            "受保护主干全绿后等待人工 PR 审批",
            SpecKind.FEAT,
            True,
            "main",
            ["forgecruise/"],
            [],
            ["forgecruise/engine.py"],
            False,
        ),
    ]
    gate_rows: list[dict[str, Any]] = []
    for cid, title_zh, kind, approved, branch, allowed, auth_prot, changed, exhausted in gate_specs:
        fm = SpecFrontmatter(
            id="SPEC-101",
            title=title_zh,
            kind=kind,
            spec_approved=approved,
            target_branch=branch,
            allowed_paths=allowed,
            authorized_protected_paths=auth_prot,
        )
        b = evaluate_path_boundaries(
            changed_files=changed,
            protected_paths=cfg.protected_paths,
            allowed_paths=fm.allowed_paths,
            authorized_protected_paths=fm.authorized_protected_paths,
        )
        is_prot = cfg.is_protected_branch(fm.target_branch)
        if fm.spec_review and not fm.spec_approved:
            verdict, status_zh, tone = "spec_review_required", "暂停 · 门控1（前置审批）", "amber"
        elif not b.passed:
            verdict, status_zh, tone = (
                "path_boundary_violation",
                "拦截 · 门控2（建 PR 前越界）",
                "rose",
            )
        elif exhausted:
            verdict, status_zh, tone = (
                "circuit_breaker_tripped",
                "熔断 · 门控3（修复超限/冲突）",
                "rose",
            )
        elif is_prot:
            verdict, status_zh, tone = (
                "awaiting_pr_approval",
                "等待 · 门控4（主干 PR 审批）",
                "blue",
            )
        else:
            verdict, status_zh, tone = "auto_merge", "放行 · 零打扰自动合入", "emerald"
        gate_rows.append(
            {
                "id": cid,
                "title_zh": title_zh,
                "verdict": verdict,
                "status_zh": status_zh,
                "tone": tone,
                "boundary_passed": b.passed,
                "unauthorized_protected": b.unauthorized_protected,
                "outside_allowed": b.outside_allowed,
                "inputs": {
                    "kind": fm.kind.value,
                    "spec_review": fm.spec_review,
                    "spec_approved": fm.spec_approved,
                    "target_branch": fm.target_branch,
                    "protected_branch": is_prot,
                    "allowed_paths": fm.allowed_paths,
                    "authorized_protected_paths": fm.authorized_protected_paths,
                    "changed_files": changed,
                },
            }
        )

    poc_policy = ReviewPolicyConfig(poc_gate_mode=PocGateMode.BLOCKING_ONLY)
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
    eligible_count = len(select_poc_eligible_findings([finding], poc_policy))
    proposal = PocProposal(
        finding_id="F-1",
        repro_possible=True,
        rel_test_path="tests/poc_repro.py",
        test_code="def test_repro(): assert False",
    )
    poc_specs = [
        (
            "poc-exit-0",
            "PoC 测试退出码 0（未复现缺陷）",
            0,
            "1 passed",
            "",
            PocInconclusivePolicy.KEEP_BLOCKING,
        ),
        (
            "poc-exit-1-assert",
            "PoC 断言红灯失败（退出码 1 · AssertionError）",
            1,
            "FAILED - AssertionError: race",
            "",
            PocInconclusivePolicy.KEEP_BLOCKING,
        ),
        (
            "poc-exit-1-import",
            "PoC 脚本自身 ImportError（无法裁决）",
            1,
            "",
            "ImportError: No module named foo",
            PocInconclusivePolicy.KEEP_BLOCKING,
        ),
        (
            "poc-exit-2-collect",
            "PoC 用例收集/语法错（退出码 2 · 保守保留）",
            2,
            "",
            "ERROR collecting: SyntaxError",
            PocInconclusivePolicy.KEEP_BLOCKING,
        ),
        (
            "poc-exit-124-keep",
            "PoC 执行超时（退出码 124 · keep_blocking）",
            124,
            "",
            "timed out",
            PocInconclusivePolicy.KEEP_BLOCKING,
        ),
        (
            "poc-exit-124-downgrade",
            "PoC 执行超时（退出码 124 · downgrade）",
            124,
            "",
            "timed out",
            PocInconclusivePolicy.DOWNGRADE,
        ),
    ]
    poc_rows: list[dict[str, Any]] = []
    for pid, title_zh, code, out, err, inc_pol in poc_specs:
        res = CommandExecutionResult(
            command="pytest poc.py", exit_code=code, stdout=out, stderr=err
        )
        cls = classify_poc_execution(res)
        upd = apply_poc_outcome(
            finding, proposal=proposal, exec_result=res, inconclusive_policy=inc_pol
        )
        poc_rows.append(
            {
                "id": pid,
                "title_zh": title_zh,
                "eligible_count": eligible_count,
                "exit_code": code,
                "stdout_sample": out,
                "stderr_sample": err,
                "inconclusive_policy": inc_pol.value,
                "classification": cls,
                "final_severity": upd.severity.value,
                "disposition": upd.disposition.value,
                "blocks_merge": upd.severity.blocks_merge,
                "tone": "emerald"
                if not upd.severity.blocks_merge
                else ("rose" if cls == "confirmed" else "amber"),
            }
        )

    lessons = [
        Lesson(
            id="LES-001",
            title="Keep leading dot",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FIX, SpecKind.FEAT],
            path_globs=["forgecruise/workspace.py"],
            cue="path norm",
            guidance="preserve .github",
        ),
        Lesson(
            id="LES-002",
            title="Unapproved candidate",
            status=LessonStatus.CANDIDATE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["forgecruise/**"],
            cue="draft",
            guidance="must stay excluded",
        ),
        Lesson(
            id="LES-003",
            title="Web UI readonly",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FEAT],
            path_globs=["web/src/**"],
            cue="web",
            guidance="GET only",
        ),
        Lesson(
            id="LES-004",
            title="Archived rule",
            status=LessonStatus.ARCHIVED,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["forgecruise/**"],
            cue="old",
            guidance="excluded",
        ),
    ]
    with tempfile.TemporaryDirectory(prefix="fc-explain-lessons-") as tmp_les:
        les_store = FilesystemLessonStore(Path(tmp_les))
        for item in lessons:
            les_store.save_lesson(item)
        inj = LessonInjector(les_store)
        req_fields = list(ReviewRequest.model_fields.keys())
        rev_params = list(inspect.signature(AgentRunner.run_review).parameters.keys())
        epistemic_rows = [
            {
                "id": "epi-coding-fix-ws",
                "stage": "Coding / Auto-Fix (FIX · forgecruise/workspace.py)",
                "selected_ids": [
                    x.id
                    for x in inj.select_for_coding(
                        SpecContract(
                            id="FIX-201",
                            title="Fix guard",
                            kind=SpecKind.FIX,
                            allowed_paths=["forgecruise/workspace.py"],
                        )
                    )
                ],
                "excluded_reason_zh": (
                    "仅选中 active 且匹配 kind+path 的 LES-001；排除 candidate/archived/不匹配项"
                ),
                "tone": "blue",
            },
            {
                "id": "epi-coding-feat-web",
                "stage": "Coding / Auto-Fix (FEAT · web/src/views/RunsView.tsx)",
                "selected_ids": [
                    x.id
                    for x in inj.select_for_coding(
                        SpecContract(
                            id="FEAT-202",
                            title="RunsView",
                            kind=SpecKind.FEAT,
                            allowed_paths=["web/src/views/RunsView.tsx"],
                        )
                    )
                ],
                "excluded_reason_zh": "仅选中匹配 web/src/** 与 feat 的 LES-003",
                "tone": "blue",
            },
            {
                "id": "epi-review-wall",
                "stage": "Independent Review / Skeptic / PoC",
                "selected_ids": [],
                "excluded_reason_zh": (
                    f"ReviewRequest 含 lessons={'lessons' in req_fields}；"
                    f"AgentRunner.run_review 签名仅接收 {rev_params}"
                ),
                "tone": "emerald",
            },
        ]

    overlap_specs = [
        ("ov-same-file", "同文件直接冲突", ["forgecruise/engine.py"], ["forgecruise/engine.py"]),
        ("ov-dir-contain", "目录包含子文件", ["forgecruise/"], ["forgecruise/engine.py"]),
        ("ov-disjoint", "前后端完全隔离路径", ["forgecruise/engine.py"], ["web/src/"]),
        (
            "ov-glob-match",
            "Glob 通配命中同目录",
            ["forgecruise/**/*.py"],
            ["forgecruise/review.py"],
        ),
        (
            "ov-sibling-files",
            "同目录不同文件互不重叠",
            ["forgecruise/store.py"],
            ["forgecruise/specs.py"],
        ),
        ("ov-dotdir", "点目录 .github 规则重叠", [".github/**"], [".github/workflows/ci.yml"]),
    ]
    overlap_rows = [
        {
            "id": oid,
            "title_zh": tz,
            "paths_a": pa,
            "paths_b": pb,
            "overlaps": ov,
            "scheduler_action_zh": "defer 延迟避让（发 scheduler.deferred）"
            if ov
            else "允许在独立 worktree 真并行执行",
            "tone": "amber" if ov else "emerald",
        }
        for oid, tz, pa, pb in overlap_specs
        for ov in [paths_may_overlap(pa, pb)]
    ]

    return {
        "source_note_zh": (
            "全部由构建期直接调用 Python 控制面真实纯函数实测生成，前端零重写业务规则。"
        ),
        "epistemic_audit": {
            "review_request_has_lessons": "lessons" in req_fields,
            "review_request_fields_count": len(req_fields),
            "run_review_params": rev_params,
        },
        "suites": [
            {
                "id": "gates_and_paths",
                "title_zh": "四道人工门控与路径边界",
                "python_sources": [
                    "forgecruise/workspace.py::evaluate_path_boundaries",
                    "forgecruise/config.py::ProjectConfig.is_protected_branch",
                ],
                "rows": gate_rows,
            },
            {
                "id": "poc_verdicts",
                "title_zh": "PoC 临时沙箱退出码裁决",
                "python_sources": [
                    "forgecruise/review.py::classify_poc_execution",
                    "forgecruise/review.py::apply_poc_outcome",
                ],
                "rows": poc_rows,
            },
            {
                "id": "epistemic_isolation",
                "title_zh": "认识论隔离与经验注入筛选",
                "python_sources": [
                    "forgecruise/harness/lessons.py::LessonInjector.select_for_coding",
                    "forgecruise/ports.py::AgentRunner.run_review",
                ],
                "rows": epistemic_rows,
            },
            {
                "id": "concurrency_overlap",
                "title_zh": "并发调度路径重叠排他判定",
                "python_sources": ["forgecruise/workspace.py::paths_may_overlap"],
                "rows": overlap_rows,
            },
        ],
    }


def extract_live_surface_audit() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="fc-explain-api-") as tmp:
        tmp_path = Path(tmp)
        save_config(tmp_path, ProjectConfig())
        store = RuntimeStore(tmp_path / "runtime.db")
        try:
            app = create_app(tmp_path, store=store)
            api_routes = sorted(
                (
                    {"path": r.path, "methods": ms, "read_only": ms == ["GET"]}
                    for r in app.routes
                    if isinstance(r, APIRoute) and r.path.startswith("/api/")
                    for ms in [sorted(m for m in (r.methods or set()) if m != "HEAD")]
                ),
                key=lambda x: x["path"],
            )
        finally:
            store.close()
    cli_entries = sorted(
        {
            *(g.name for g in cli_app.registered_groups if g.name),
            *(c.name for c in cli_app.registered_commands if c.name),
        }
    )
    return {
        "api_routes": api_routes,
        "all_api_readonly": bool(api_routes) and all(r["read_only"] for r in api_routes),
        "cli_entries": cli_entries,
    }


# ---------------------------------------------------------------------------
# Compilation, Validation, Budgets & Refresh
# ---------------------------------------------------------------------------


def discover_required_source_files(repo_root: Path) -> tuple[list[str], list[str]]:
    py_files = sorted(
        p.relative_to(repo_root).as_posix()
        for p in (repo_root / "forgecruise").rglob("*.py")
        if p.name != "__init__.py"
    )
    web_files = sorted(
        p.relative_to(repo_root).as_posix()
        for p in (repo_root / "web" / "src").rglob("*")
        if p.is_file()
        and p.suffix in {".ts", ".tsx"}
        and not p.name.endswith((".test.ts", ".test.tsx"))
        and p.name not in {"testSetup.ts", "schema.d.ts"}
    )
    return py_files, web_files


def load_model(repo_root: Path) -> ArchitectureModel:
    model_path = repo_root / MODEL_YAML_REL
    if not model_path.is_file():
        raise ExplainBuildError(f"Missing {MODEL_YAML_REL.as_posix()}")
    try:
        return ArchitectureModel.model_validate(
            yaml.safe_load(model_path.read_text(encoding="utf-8"))
        )
    except ValidationError as exc:
        raise ExplainBuildError(f"Invalid {MODEL_YAML_REL.as_posix()}: {exc}") from exc


def validate_cognitive_budgets(model: ArchitectureModel, repo_root: Path) -> dict[str, Any]:
    l0_nodes = len(model.l0_loop.nodes)
    l0_intro_cjk = len(CJK_RE.findall(model.meta.l0_intro_zh))
    max_sb_nodes = max(len(sb.nodes) for sb in model.storyboards)
    tooling_files = [
        repo_root / "scripts" / "build_explain.py",
        repo_root / "scripts" / "showcase_template.html",
    ]
    tooling_loc = sum(
        len(p.read_text(encoding="utf-8").splitlines()) for p in tooling_files if p.is_file()
    )
    model_path = repo_root / MODEL_YAML_REL
    model_loc = (
        len(model_path.read_text(encoding="utf-8").splitlines()) if model_path.is_file() else 0
    )

    errors: list[str] = []
    if l0_nodes > MAX_L0_NODES:
        errors.append(f"L0 node count {l0_nodes} > {MAX_L0_NODES}")
    if l0_intro_cjk > MAX_L0_INTRO_CJK:
        errors.append(f"L0 intro CJK {l0_intro_cjk} > {MAX_L0_INTRO_CJK}")
    if max_sb_nodes > MAX_L1_STORYBOARD_NODES:
        errors.append(f"L1 storyboard nodes {max_sb_nodes} > {MAX_L1_STORYBOARD_NODES}")
    if tooling_loc > MAX_TOOLING_LOC:
        errors.append(f"Explainability tooling LOC {tooling_loc} > {MAX_TOOLING_LOC}")
    if model_loc > MAX_MODEL_LOC:
        errors.append(f"Semantic model.yaml LOC {model_loc} > {MAX_MODEL_LOC}")
    if errors:
        raise ExplainBuildError("Cognitive/anti-bloat budget violation: " + "; ".join(errors))
    return {
        "l0_nodes": l0_nodes,
        "l0_nodes_budget": MAX_L0_NODES,
        "l0_intro_cjk": l0_intro_cjk,
        "l0_intro_cjk_budget": MAX_L0_INTRO_CJK,
        "max_storyboard_nodes": max_sb_nodes,
        "max_storyboard_nodes_budget": MAX_L1_STORYBOARD_NODES,
        "tooling_loc": tooling_loc,
        "tooling_loc_budget": MAX_TOOLING_LOC,
        "model_loc": model_loc,
        "model_loc_budget": MAX_MODEL_LOC,
    }


def compile_ir(
    repo_root: Path, *, strict_hashes: bool = True
) -> tuple[dict[str, Any], dict[tuple[str, str], str]]:
    model = load_model(repo_root)
    budgets = validate_cognitive_budgets(model, repo_root)

    layer_ids = {layer.id for layer in model.layers}
    comp_ids = {c.id for c in model.components}
    if len(comp_ids) != len(model.components):
        raise ExplainBuildError("Duplicate component id in docs/explain/model.yaml")

    required_py, required_web = discover_required_source_files(repo_root)
    declared_files: set[str] = set()
    for comp in model.components:
        if comp.layer not in layer_ids:
            raise ExplainBuildError(
                f"Component {comp.id!r} references unknown layer {comp.layer!r}"
            )
        for rel in comp.files:
            if not (repo_root / rel).is_file():
                raise ExplainBuildError(f"Component {comp.id!r} references missing file {rel!r}")
            declared_files.add(rel)

    missing_py = [f for f in required_py if f not in declared_files]
    missing_web = [f for f in required_web if f not in declared_files]
    if missing_py or missing_web:
        raise ExplainBuildError(
            f"Uncovered modules in model.yaml: python={missing_py}, web={missing_web}"
        )

    l0_nids = {n.id for n in model.l0_loop.nodes}
    l0_eids = {e.id for e in model.l0_loop.edges}
    sb_ids = {sb.id for sb in model.storyboards}
    for n in model.l0_loop.nodes:
        if n.component_id not in comp_ids:
            raise ExplainBuildError(
                f"L0 node {n.id!r} references unknown component {n.component_id}"
            )
    for sc in model.l0_loop.scenarios:
        if (
            sc.storyboard_id not in sb_ids
            or not set(sc.active_nodes) <= l0_nids
            or not set(sc.active_edges) <= l0_eids
        ):
            raise ExplainBuildError(
                f"Scenario {sc.id!r} has invalid node/edge/storyboard reference"
            )
    for sb in model.storyboards:
        sb_nids = {n.id for n in sb.nodes}
        if not set(sb.related_components) <= comp_ids:
            raise ExplainBuildError(f"Storyboard {sb.id!r} references unknown component")
        for edge in sb.edges:
            if edge.from_node not in sb_nids or edge.to not in sb_nids:
                raise ExplainBuildError(f"Storyboard {sb.id!r} edge references unknown node")
        for st in sb.steps:
            if not set(st.highlight_nodes) <= sb_nids:
                raise ExplainBuildError(f"Storyboard {sb.id!r} step highlights unknown node")

    sym_cache: dict[str, dict[str, dict[str, Any]]] = {}
    computed_hashes: dict[tuple[str, str], str] = {}
    stale_errors: list[str] = []
    compiled_components: list[dict[str, Any]] = []

    for comp in model.components:
        resolved_bindings: list[dict[str, Any]] = []
        for binding in comp.code_bindings:
            live_hash, symbols_info = compute_binding_hash(
                repo_root, binding.file, binding.symbols, sym_cache
            )
            computed_hashes[(comp.id, binding.file)] = live_hash
            if strict_hashes and binding.ast_hash != live_hash:
                stale_errors.append(
                    f"{comp.id} ({binding.file}): recorded={binding.ast_hash!r}, live={live_hash!r}"
                )
            resolved_bindings.append(
                {"file": binding.file, "ast_hash": live_hash, "symbols": symbols_info}
            )

        resolved_tests: list[dict[str, str]] = []
        for t_ref in comp.test_bindings:
            if "::" not in t_ref:
                raise ExplainBuildError(f"Test binding must be 'path::func': {t_ref!r}")
            t_file, t_sym = t_ref.split("::", 1)
            _, t_info = compute_binding_hash(repo_root, t_file, [t_sym], sym_cache)
            resolved_tests.append(
                {
                    "ref": t_ref,
                    "file": t_file,
                    "symbol": t_sym,
                    "line": str(t_info[0]["start_line"]),
                }
            )

        compiled_components.append(
            {
                "id": comp.id,
                "layer": comp.layer,
                "name_zh": comp.name_zh,
                "one_liner": comp.one_liner,
                "anti_goal": comp.anti_goal,
                "truth_sources": comp.truth_sources,
                "invariants": comp.invariants,
                "failure_modes": [fm.model_dump() for fm in comp.failure_modes],
                "files": [
                    {
                        "path": f,
                        "loc": len((repo_root / f).read_text(encoding="utf-8").splitlines()),
                    }
                    for f in comp.files
                ],
                "code_bindings": resolved_bindings,
                "test_bindings": resolved_tests,
            }
        )

    if stale_errors:
        raise ExplainBuildError(
            "AST staleness detected — core logic changed without reviewing model.yaml:\n  - "
            + "\n  - ".join(stale_errors)
            + "\nReview model.yaml semantics, then run: "
            + "python3 scripts/build_explain.py --refresh-hashes"
        )

    truth_matrix = build_python_truth_matrix()
    surface_audit = extract_live_surface_audit()
    ir: dict[str, Any] = {
        "schema_version": model.schema_version,
        "meta": model.meta.model_dump(),
        "budgets": budgets,
        "stats": {
            "python_files": len(required_py),
            "web_files": len(required_web),
            "logical_components": len(compiled_components),
            "storyboards": len(model.storyboards),
            "api_routes": len(surface_audit["api_routes"]),
            "all_api_readonly": surface_audit["all_api_readonly"],
            "cli_entries": len(surface_audit["cli_entries"]),
        },
        "layers": [layer.model_dump() for layer in sorted(model.layers, key=lambda x: x.order)],
        "l0_loop": model.l0_loop.model_dump(by_alias=True),
        "storyboards": [
            sb.model_dump(by_alias=True) for sb in sorted(model.storyboards, key=lambda x: x.order)
        ],
        "components": compiled_components,
        "truth_matrix": truth_matrix,
        "surface_audit": surface_audit,
    }
    return ir, computed_hashes


def refresh_model_hashes(repo_root: Path, computed_hashes: dict[tuple[str, str], str]) -> None:
    model_path = repo_root / MODEL_YAML_REL
    lines = model_path.read_text(encoding="utf-8").splitlines()
    out: list[str] = []
    cur_comp: str | None = None
    cur_file: str | None = None
    pending: str | None = None
    in_bindings = False

    def flush() -> None:
        nonlocal pending
        if pending is not None:
            out.append(f'        ast_hash: "{pending}"')
            pending = None

    for line in lines:
        if m := re.match(r"^  - id:\s*([a-z0-9-]+)\s*$", line):
            flush()
            cur_comp, cur_file, in_bindings = m.group(1), None, False
            out.append(line)
            continue
        if re.match(r"^    code_bindings:\s*$", line):
            in_bindings = True
            out.append(line)
            continue
        if re.match(r"^    [a-z_]+:", line):
            flush()
            in_bindings, cur_file = False, None
            out.append(line)
            continue
        if in_bindings:
            if fm := re.match(r"^      - file:\s*(.+?)\s*$", line):
                flush()
                cur_file = fm.group(1).strip().strip("\"'")
                out.append(line)
                continue
            if re.match(r"^        ast_hash:", line):
                if cur_comp and cur_file:
                    out.append(f'        ast_hash: "{computed_hashes[(cur_comp, cur_file)]}"')
                    pending = None
                continue
            if re.match(r"^        symbols:", line):
                out.append(line)
                if cur_comp and cur_file:
                    pending = computed_hashes[(cur_comp, cur_file)]
                continue
        out.append(line)
    flush()
    model_path.write_text("\n".join(out) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Artifact Renderers & Rasoi Structural Diff
# ---------------------------------------------------------------------------


def render_showcase_html(ir: dict[str, Any], repo_root: Path) -> str:
    tpl = (repo_root / TEMPLATE_HTML_REL).read_text(encoding="utf-8")
    placeholder = "/*__FORGECRUISE_IR_JSON__*/null"
    if placeholder not in tpl:
        raise ExplainBuildError(f"Template missing placeholder {placeholder!r}")
    payload = json.dumps(ir, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html = tpl.replace(placeholder, payload, 1)
    lower = html.lower()
    if "http://" in lower or "https://" in lower:
        raise ExplainBuildError("Rendered showcase.html contains forbidden external URL")
    if (size := len(html.encode("utf-8"))) >= MAX_SHOWCASE_BYTES:
        raise ExplainBuildError(f"Rendered showcase.html exceeds 250 KB budget ({size} bytes)")
    return html


def render_codebase_map_markdown(ir: dict[str, Any]) -> str:
    layers_by_id = {layer["id"]: layer for layer in ir["layers"]}
    stats = ir["stats"]
    rev_has_les = ir["truth_matrix"]["epistemic_audit"]["review_request_has_lessons"]
    lines = [
        "<!-- Auto-generated by `python3 scripts/build_explain.py` "
        "from `docs/explain/model.yaml`. -->",
        "",
        "# 架构与源码地图：逻辑子系统、风险边界与模块索引",
        "",
        "ForgeCruise 采用顶层扁平化包结构：Python 核心控制面位于 "
        "[`forgecruise/`](../../forgecruise/)，100% 只读工程控制台位于 "
        "[`web/`](../../web/)。零代码优先的四级交互式架构图谱请直接双击打开 "
        "[`docs/showcase.html`](../showcase.html)。",
        "",
        f"> **实时基线**：{stats['logical_components']} 个逻辑子系统 · "
        f"{stats['python_files']} 个 Python 模块 · {stats['web_files']} 个核心 Web 模块 · "
        f"{stats['api_routes']} 条只读 GET API（`all_readonly={stats['all_api_readonly']}`） · "
        f"`ReviewRequest` 含 `lessons`：`{rev_has_les}`。",
        "",
        "---",
        "",
        "## 一、自上而下逻辑子系统与风险边界（按五层架构）",
        "",
    ]
    for layer in ir["layers"]:
        lines += [
            f"### {layer['order']}. {layer['name_zh']}（{layer['subtitle_zh']}）",
            "",
            "| 逻辑子系统 | 职责与边界 | 核心不变量与失效兜底 | 关联源码 |",
            "| --- | --- | --- | --- |",
        ]
        for c in ir["components"]:
            if c["layer"] != layer["id"]:
                continue
            files_md = "、".join(f"[`{f['path']}`](../../{f['path']})" for f in c["files"][:4])
            if len(c["files"]) > 4:
                files_md += f" 等 {len(c['files'])} 个文件"
            fm = c["failure_modes"][0]
            lines.append(
                f"| **{c['name_zh']}** (`{c['id']}`) | "
                f"{c['one_liner']}<br>**边界**：{c['anti_goal']} | "
                f"**不变量**：{c['invariants'][0]}<br>"
                f"**兜底**：{fm['guardrail']}（`{fm['recovery_cli']}`） | {files_md} |"
            )
        lines.append("")

    lines += [
        "---",
        "",
        "## 二、单任务核心状态机与四道人工门控",
        "",
        "```mermaid",
        "flowchart TD",
        '    Start["Spec 契约 (ready)"] --> Gate1{"feat 且未审批?"}',
        '    Gate1 -->|"是"| P1["暂停: spec_review_required"]',
        '    Gate1 -->|"否"| Claim["并发调度认领 + 路径重叠排他"]',
        '    Claim --> Code["隔离 Worktree 编码 (禁 Hook + 脱敏 + 注入 active 经验)"]',
        '    Code --> Guard{"路径边界 & Spec 防篡改通过?"}',
        '    Guard -->|"越界"| P2["拦截: path_boundary_violation (建 PR 前)"]',
        '    Guard -->|"通过"| PR["提交并同步原生 PR"]',
        '    PR --> Review["独立三层审查 + 临时沙箱 PoC (0 经验隔离)"]',
        '    Review -->|"实锤阻塞项且未超限"| Fix["有界 Auto-Fix (最多 max_autofix_rounds 轮)"]',
        "    Fix --> Guard",
        '    Review -->|"超限或真实冲突"| P3["熔断: circuit_breaker_tripped"]',
        '    Review -->|"0 Blocker & 0 Major"| Verify["确定性 verify_cmd + 托管 CI"]',
        '    Verify -->|"失败且未超限"| Fix',
        '    Verify -->|"失败且超限"| P3',
        '    Verify -->|"通过"| Branch{"受保护目标分支?"}',
        '    Branch -->|"是"| P4["等待: awaiting_pr_approval"]',
        '    Branch -->|"否"| Merge["串行 Merge Queue + 试合并复验 + 归档至 archive/"]',
        '    P4 -->|"人工批准"| Merge',
        "```",
        "",
        "---",
        "",
        "## 三、全仓物理文件归属索引（100% CI 覆盖校验）",
        "",
        "| 文件路径 | 所属逻辑子系统 | 架构层级 | 行数 |",
        "| --- | --- | --- | --- |",
    ]
    file_rows: dict[str, tuple[list[str], str, int]] = {}
    for c in ir["components"]:
        lname = layers_by_id[c["layer"]]["name_zh"]
        for f in c["files"]:
            file_rows.setdefault(f["path"], ([], lname, f["loc"]))[0].append(c["name_zh"])
    for path in sorted(file_rows):
        comps, lname, loc = file_rows[path]
        lines.append(f"| [`{path}`](../../{path}) | {' / '.join(comps)} | {lname} | {loc} |")

    lines += [
        "",
        "---",
        "",
        "## 四、防漂移与结构演进对比（Rasoi 模式）",
        "",
        "- **防漂移检查**：`python3 scripts/build_explain.py --check`",
        "- **刷新 AST 指纹**：更新 [`docs/explain/model.yaml`](../explain/model.yaml) "
        "后运行 `python3 scripts/build_explain.py --refresh-hashes`",
        "- **PR 架构结构 Diff**：`python3 scripts/build_explain.py --diff origin/master`",
        "",
        "进一步了解遥测与经验闭环请阅读 [Harness 自演进详解](harness-evolution.md)；"
        "日常操作请查阅 [实战工作流手册](workflow-guide.md)。",
        "",
    ]
    return "\n".join(lines)


def compute_structural_diff(base_ir: dict[str, Any], head_ir: dict[str, Any]) -> dict[str, Any]:
    base_c = {c["id"]: c for c in base_ir.get("components", [])}
    head_c = {c["id"]: c for c in head_ir.get("components", [])}
    added, removed = sorted(set(head_c) - set(base_c)), sorted(set(base_c) - set(head_c))
    modified: list[dict[str, Any]] = []
    for cid in sorted(set(base_c) & set(head_c)):
        bc, hc = base_c[cid], head_c[cid]
        bh = {b["file"]: b["ast_hash"] for b in bc.get("code_bindings", [])}
        hh = {b["file"]: b["ast_hash"] for b in hc.get("code_bindings", [])}
        drifted = sorted(f for f in set(bh) | set(hh) if bh.get(f) != hh.get(f))
        inv_chg = bc.get("invariants") != hc.get("invariants")
        fm_chg = bc.get("failure_modes") != hc.get("failure_modes")
        files_chg = [f["path"] for f in bc.get("files", [])] != [
            f["path"] for f in hc.get("files", [])
        ]
        if drifted or inv_chg or fm_chg or files_chg:
            modified.append(
                {
                    "id": cid,
                    "name_zh": hc["name_zh"],
                    "drifted_files": drifted,
                    "invariants_changed": inv_chg,
                    "failure_modes_changed": fm_chg,
                    "files_changed": files_chg,
                }
            )

    def _flat(ir_obj: dict[str, Any]) -> dict[str, Any]:
        return {
            f"{s['id']}::{r['id']}": {
                k: r[k]
                for k in (
                    "verdict",
                    "classification",
                    "final_severity",
                    "disposition",
                    "overlaps",
                    "selected_ids",
                )
                if k in r
            }
            for s in ir_obj.get("truth_matrix", {}).get("suites", [])
            for r in s.get("rows", [])
        }

    bv, hv = _flat(base_ir), _flat(head_ir)
    verdict_changes = [
        {"case": k, "before": bv.get(k), "after": hv.get(k)}
        for k in sorted(set(bv) | set(hv))
        if bv.get(k) != hv.get(k)
    ]
    return {
        "added_components": added,
        "removed_components": removed,
        "modified_components": modified,
        "truth_verdict_changes": verdict_changes,
        "has_changes": bool(added or removed or modified or verdict_changes),
    }


def render_structural_diff_markdown(diff: dict[str, Any], base_label: str) -> str:
    if not diff["has_changes"]:
        return (
            f"### 架构结构 Diff（对比 `{base_label}`）\n\n"
            "未检测到逻辑子系统、核心符号指纹或真值裁决变化。\n"
        )
    lines = [f"### 架构结构 Diff（对比 `{base_label}`）", ""]
    if diff["added_components"]:
        lines.append(
            f"- **新增逻辑子系统**：{', '.join(f'`{c}`' for c in diff['added_components'])}"
        )
    if diff["removed_components"]:
        lines.append(
            f"- **移除逻辑子系统**：{', '.join(f'`{c}`' for c in diff['removed_components'])}"
        )
    if diff["modified_components"]:
        lines.append("- **发生结构或逻辑演进的子系统**：")
        for it in diff["modified_components"]:
            tags = [
                *(
                    ["AST 逻辑变更: " + ", ".join(it["drifted_files"])]
                    if it["drifted_files"]
                    else []
                ),
                *(["不变量变化"] if it["invariants_changed"] else []),
                *(["失效兜底变化"] if it["failure_modes_changed"] else []),
                *(["文件归属变化"] if it["files_changed"] else []),
            ]
            lines.append(f"  - `{it['id']}`（{it['name_zh']}）：{'；'.join(tags)}")
    if diff["truth_verdict_changes"]:
        lines.append("- **控制面真值矩阵裁决变化（高风险审查点）**：")
        for ch in diff["truth_verdict_changes"]:
            lines.append(f"  - `{ch['case']}`：`{ch['before']}` -> `{ch['after']}`")
    return "\n".join(lines) + "\n"


def _load_ir_from_git_ref(repo_root: Path, git_ref: str) -> dict[str, Any]:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "show", f"{git_ref}:{IR_JSON_REL.as_posix()}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    return (
        json.loads(proc.stdout)
        if proc.returncode == 0
        else {"components": [], "truth_matrix": {"suites": []}}
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ForgeCruise explainability compiler & verifier")
    parser.add_argument("--check", action="store_true", help="Strict CI verification mode")
    parser.add_argument(
        "--refresh-hashes", action="store_true", help="Refresh AST hashes in model.yaml and rebuild"
    )
    parser.add_argument(
        "--diff", metavar="GIT_REF", help="Print structural architecture diff against git ref"
    )
    args = parser.parse_args(argv)

    if args.refresh_hashes:
        _, hashes = compile_ir(REPO_ROOT, strict_hashes=False)
        refresh_model_hashes(REPO_ROOT, hashes)
        ir, _ = compile_ir(REPO_ROOT, strict_hashes=True)
    else:
        ir, _ = compile_ir(REPO_ROOT, strict_hashes=not args.diff)

    if args.diff:
        print(
            render_structural_diff_markdown(
                compute_structural_diff(_load_ir_from_git_ref(REPO_ROOT, args.diff), ir), args.diff
            )
        )
        return 0

    targets = [
        (REPO_ROOT / IR_JSON_REL, json.dumps(ir, ensure_ascii=False, indent=2) + "\n"),
        (REPO_ROOT / SHOWCASE_HTML_REL, render_showcase_html(ir, REPO_ROOT)),
        (REPO_ROOT / CODEBASE_MAP_REL, render_codebase_map_markdown(ir)),
    ]
    showcase_bytes = len(targets[1][1].encode("utf-8"))
    if args.check:
        mismatches = [
            p.relative_to(REPO_ROOT).as_posix()
            for p, exp in targets
            if not p.is_file() or p.read_text(encoding="utf-8") != exp
        ]
        if mismatches:
            raise ExplainBuildError(
                f"Explainability artifacts out of sync: {mismatches}. "
                "Run `python3 scripts/build_explain.py`."
            )
        b = ir["budgets"]
        print(
            f"OK: {ir['stats']['logical_components']} components, "
            f"tooling={b['tooling_loc']}/{b['tooling_loc_budget']} LOC, "
            f"model={b['model_loc']}/{b['model_loc_budget']} LOC, "
            f"showcase={showcase_bytes} bytes."
        )
        return 0

    for path, content in targets:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    print(
        f"Built {IR_JSON_REL.as_posix()}, "
        f"{SHOWCASE_HTML_REL.as_posix()} ({showcase_bytes} bytes), "
        f"and {CODEBASE_MAP_REL.as_posix()}."
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ExplainBuildError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
