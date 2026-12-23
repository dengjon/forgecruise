#!/usr/bin/env python3
"""Deterministic ForgeCruise architecture explorer data extractor and verifier.

Extracts:
- Python & TypeScript AST module graphs, dependency edges, and symbol ranges
- Test file symbol index for verifying tour `test_refs`
- Pydantic domain models & `StrEnum` definitions from `forgecruise/models.py`
- Configuration schemas, defaults, validation bounds, override precedence & env vars
- Typer CLI subcommand tree and read-only FastAPI `/api/*` routes
- Dual-granularity Chinese walkthrough tours (`docs/zh/tours/*.md`) with strict AST anchor checks
- Four genuine `MockRunner` / `WorkflowEngine` / `ReviewOrchestrator` / `ConcurrentScheduler` traces
- Deterministic `docs/zh/codebase-map.md` Markdown projection
  (`--sync-codebase-map` / `--check-codebase-map`)
"""

from __future__ import annotations

import argparse
import ast
import inspect
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterable, Mapping
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, get_args, get_origin

REPO_ROOT = Path(__file__).resolve().parents[2]


def _candidate_venvs() -> list[Path]:
    """Return candidate virtualenvs to auto-reexec into when ambient Python lacks deps."""
    candidates: list[Path] = [REPO_ROOT / ".venv"]
    state_dir = os.environ.get("FORGECRUISE_STATE_DIR", "").strip()
    if state_dir:
        candidates.append(Path(state_dir).expanduser() / "venv")
    return candidates


try:
    import fastapi  # noqa: F401
    import pydantic  # noqa: F401
    import typer  # noqa: F401
    import yaml  # noqa: F401
except ModuleNotFoundError:
    current_prefix = Path(sys.prefix).resolve()
    for venv_dir in _candidate_venvs():
        venv_python = venv_dir / "bin" / "python"
        if venv_python.is_file() and current_prefix != venv_dir.resolve():
            os.execv(str(venv_python), [str(venv_python), *sys.argv])
    raise

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import forgecruise.config as fc_config  # noqa: E402
import forgecruise.models as fc_models  # noqa: E402
import typer.main as typer_main  # noqa: E402
import yaml as yaml_mod  # noqa: E402
from fastapi.routing import APIRoute  # noqa: E402
from forgecruise.api.app import create_app  # noqa: E402
from forgecruise.cli.main import app as cli_app  # noqa: E402
from forgecruise.config import (  # noqa: E402
    MergeFreshnessPolicy,
    PathOverlapPolicy,
    ProjectConfig,
    ReviewPolicyConfig,
    runtime_db_path,
    save_config,
    specs_root_path,
)
from forgecruise.engine import WorkflowEngine  # noqa: E402
from forgecruise.harness.lessons import FilesystemLessonStore, LessonInjector  # noqa: E402
from forgecruise.hosts.local import LocalGitAdapter  # noqa: E402
from forgecruise.models import (  # noqa: E402
    CodingRequest,
    CodingResult,
    FindingSeverity,
    FindingVerificationVerdict,
    Lesson,
    LessonStatus,
    NeedsHumanGate,
    PocGateMode,
    PocProposal,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    RunPhase,
    SpecKind,
    StepKind,
)
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario  # noqa: E402
from forgecruise.scheduler import ConcurrentScheduler  # noqa: E402
from forgecruise.specs import FilesystemSpecStore  # noqa: E402
from forgecruise.store import RuntimeStore  # noqa: E402
from forgecruise.workspace import GitWorktreeSandbox  # noqa: E402
from pydantic import BaseModel, ConfigDict, Field, ValidationError  # noqa: E402
from pydantic_core import PydanticUndefined  # noqa: E402

SCHEMA_VERSION = "1.0"
MODULES_YAML_REL = Path("docs/zh/modules.yaml")
TOURS_DIR_REL = Path("docs/zh/tours")
OVERVIEW_MD_REL = Path("docs/zh/README.md")
CODEBASE_MAP_REL = Path("docs/zh/codebase-map.md")
MAX_SNIPPET_LINES = 80

REQUIRED_DOMAIN_IDS: tuple[str, ...] = (
    "domain-surface",
    "domain-control-plane",
    "domain-sandbox-adapters",
    "domain-review-isolation",
    "domain-observability-harness",
)

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n(.*))?\Z", re.DOTALL)
_TS_IMPORT_RE = re.compile(
    r"""(?:^|\n)\s*(?:import|export)\s+(?:type\s+)?(?:[\s\S]*?\s+from\s+)?["'](\.[^"']+)["']""",
    re.MULTILINE,
)
_TS_EXPORT_DECL_RE = re.compile(
    r"^export\s+(?:default\s+)?(?:(async)\s+)?"
    r"(function|const|let|class|interface|type|enum)\s+"
    r"([A-Za-z_$][A-Za-z0-9_$]*)"
)
_HEX_SHA_RE = re.compile(r"\b[0-9a-f]{40}\b")
_SHORT_SHA_CONTEXT_RE = re.compile(r"(?<=\()[0-9a-f]{7,12}(?=\))|(?<= at )[0-9a-f]{7,12}\b")
_HOME_PREFIX = "/" + "home" + "/"
_HOME_PATH_RE = re.compile(_HOME_PREFIX + r"[^/\s'\"`<>|]+(?:/[^\s'\"`<>|]*)?")
_TMP_PATH_RE = re.compile(r"(?:/private)?/tmp/fc-explorer-[^\s'\"`<>|]+")
_PYTEST_TIMING_RE = re.compile(r"\bin\s+\d+\.\d+s\b")
_DIFF_INDEX_RE = re.compile(r"^(index\s+)[0-9a-f]{7,40}\.\.[0-9a-f]{7,40}", re.MULTILINE)
_GIT_FIXED_DATE = "2026-01-01T00:00:00Z"


class ExplorerExtractionError(RuntimeError):
    """Raised when taxonomy coverage, tour anchors, or extraction invariants fail."""


# ----------------------------------------------------------------------
# Declarative Taxonomy & Dual-Granularity Tour Pydantic Schemas
# ----------------------------------------------------------------------


class DomainDefinition(BaseModel):
    """Semantic architectural domain entry declared in `docs/zh/modules.yaml`."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    order: int = Field(ge=1)
    name_zh: str = Field(min_length=1)
    subtitle_zh: str = Field(default="")
    description_zh: str = Field(min_length=1)


class ModuleTaxonomyEntry(BaseModel):
    """Single module metadata entry declared in `docs/zh/modules.yaml`."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1)
    domain: str = Field(min_length=1)
    title_zh: str = Field(min_length=1)
    summary_zh: str = Field(min_length=1)
    invariants_zh: list[str] = Field(min_length=1)


class ModuleTaxonomyFile(BaseModel):
    """Root structure of `docs/zh/modules.yaml`."""

    model_config = ConfigDict(extra="forbid")

    domains: list[DomainDefinition] = Field(min_length=5)
    modules: list[ModuleTaxonomyEntry] = Field(min_length=1)


class CodeAnchor(BaseModel):
    """Code or test anchor inside a tour step or deep-dive branch."""

    model_config = ConfigDict(extra="forbid")

    file: str = Field(min_length=1)
    symbol: str = Field(min_length=1)
    label: str | None = None
    context_lines: int = Field(default=3, ge=0, le=30)


class ResolvedCodeAnchor(CodeAnchor):
    """AST-verified code anchor augmented with exact line bounds and verbatim snippet."""

    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    snippet_start_line: int = Field(ge=1)
    snippet_end_line: int = Field(ge=1)
    language: Literal["python", "typescript", "tsx"]
    signature: str = ""
    snippet: str
    truncated: bool = False


class TourGraphNode(BaseModel):
    """Visual architecture node inside a tour's diagram graph."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    module: str = Field(min_length=1)
    group: str = Field(min_length=1)
    badge: str | None = None


class TourGraphEdge(BaseModel):
    """Directed edge between two nodes inside a tour's diagram graph."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str = Field(min_length=1)
    from_node: str = Field(alias="from", min_length=1)
    to: str = Field(min_length=1)
    label: str | None = None
    kind: str = Field(default="flow", min_length=1)


class TourGraph(BaseModel):
    """Macro graph topology shared by all Level 1 steps in a tour."""

    model_config = ConfigDict(extra="forbid")

    nodes: list[TourGraphNode] = Field(min_length=1)
    edges: list[TourGraphEdge] = Field(default_factory=list)


class TourDeepDive(BaseModel):
    """Level 2 expandable micro implementation detail branch attached to a step."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    explanation: str = Field(min_length=1)
    extra_nodes: list[TourGraphNode] = Field(default_factory=list)
    extra_edges: list[TourGraphEdge] = Field(default_factory=list)
    code_refs: list[CodeAnchor] = Field(default_factory=list)
    test_refs: list[CodeAnchor] = Field(default_factory=list)


class TourStep(BaseModel):
    """Level 1 macro framework walkthrough step with optional Level 2 deep-dive branches."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    why: str = Field(min_length=1)
    active_nodes: list[str] = Field(default_factory=list)
    active_edges: list[str] = Field(default_factory=list)
    boundary_tags: list[str] = Field(default_factory=list)
    code_refs: list[CodeAnchor] = Field(default_factory=list)
    test_refs: list[CodeAnchor] = Field(default_factory=list)
    deep_dives: list[TourDeepDive] = Field(default_factory=list)


class TourDocument(BaseModel):
    """Strict schema for a dual-granularity Chinese walkthrough tour (`docs/zh/tours/*.md`)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    order: int = Field(ge=1)
    title: str = Field(min_length=1)
    subtitle: str = Field(min_length=1)
    category: str = Field(min_length=1)
    estimated_minutes: int = Field(ge=1, le=180)
    entry_trigger: str = Field(min_length=1)
    related_trace_id: str | None = None
    graph: TourGraph
    steps: list[TourStep] = Field(min_length=1)
    body_markdown: str = Field(default="")


# ----------------------------------------------------------------------
# Path & JSON Helpers
# ----------------------------------------------------------------------


def _to_repo_posix(path: Path, repo_root: Path = REPO_ROOT) -> str:
    return path.resolve().relative_to(repo_root.resolve()).as_posix()


def _normalize_rel_posix(raw: str) -> str:
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _json_safe(value: Any) -> Any:
    """Convert Python/Pydantic runtime values into deterministic JSON-serializable primitives."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_json_safe(item) for item in value), key=str)
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    return str(value)


def _format_type_annotation(annotation: Any) -> str:
    """Format a Python typing annotation into a concise human-readable type string."""
    if annotation is None or annotation is type(None):
        return "None"
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is None:
        if isinstance(annotation, type):
            return annotation.__name__
        return str(annotation).replace("typing.", "")
    if origin is Literal:
        rendered = ", ".join(repr(arg) for arg in args)
        return f"Literal[{rendered}]"
    origin_name = getattr(origin, "__name__", str(origin))
    if origin_name in ("UnionType", "Union"):
        return " | ".join(_format_type_annotation(arg) for arg in args)
    if args:
        inner = ", ".join(_format_type_annotation(arg) for arg in args)
        return f"{origin_name}[{inner}]"
    return origin_name


def _scrub_text_paths(
    text: str,
    *,
    replacements: Iterable[tuple[str, str]] = (),
    sha_map: dict[str, str] | None = None,
) -> str:
    """Remove any workstation or temporary paths and optionally normalize commit SHAs."""
    out = text
    for old, new in replacements:
        if old:
            out = out.replace(old, new)
    repo_str = str(REPO_ROOT.resolve())
    if repo_str:
        out = out.replace(repo_str, "<repo>")
    home_str = str(Path.home().resolve())
    if home_str:
        out = out.replace(home_str, "<home>")
    out = _TMP_PATH_RE.sub("<workspace>", out)
    out = _HOME_PATH_RE.sub("<home>", out)
    out = _PYTEST_TIMING_RE.sub("in 0.01s", out)
    out = _DIFF_INDEX_RE.sub(r"\1sha0000..sha0001", out)
    if sha_map is not None:

        def _replace_sha(match: re.Match[str]) -> str:
            raw_sha = match.group(0)
            if raw_sha not in sha_map:
                label = f"commit-{len(sha_map) + 1:03d}"
                sha_map[raw_sha] = label
            return sha_map[raw_sha]

        out = _HEX_SHA_RE.sub(_replace_sha, out)

        def _replace_short_sha(match: re.Match[str]) -> str:
            short = match.group(0)
            for full_sha, label in sha_map.items():
                if full_sha.startswith(short):
                    return label
            if short not in sha_map:
                sha_map[short] = f"commit-{len(sha_map) + 1:03d}"
            return sha_map[short]

        out = _SHORT_SHA_CONTEXT_RE.sub(_replace_short_sha, out)
    return out


# ----------------------------------------------------------------------
# Taxonomy Loading & Validation
# ----------------------------------------------------------------------


def load_module_taxonomy(repo_root: Path = REPO_ROOT) -> ModuleTaxonomyFile:
    """Load and strictly validate `docs/zh/modules.yaml` against the repository tree."""
    taxonomy_path = repo_root / MODULES_YAML_REL
    if not taxonomy_path.is_file():
        raise ExplorerExtractionError(
            f"Missing module taxonomy file: {MODULES_YAML_REL.as_posix()}"
        )

    raw = yaml_mod.safe_load(taxonomy_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ExplorerExtractionError(f"Expected YAML mapping in {MODULES_YAML_REL.as_posix()}")

    try:
        taxonomy = ModuleTaxonomyFile.model_validate(raw)
    except ValidationError as exc:
        raise ExplorerExtractionError(f"Invalid {MODULES_YAML_REL.as_posix()}: {exc}") from exc

    domain_ids = {dom.id for dom in taxonomy.domains}
    missing_domains = [dom_id for dom_id in REQUIRED_DOMAIN_IDS if dom_id not in domain_ids]
    if missing_domains:
        raise ExplorerExtractionError(
            f"{MODULES_YAML_REL.as_posix()} is missing required domains: {missing_domains}"
        )

    seen_paths: set[str] = set()
    for entry in taxonomy.modules:
        norm = _normalize_rel_posix(entry.path)
        if norm != entry.path:
            raise ExplorerExtractionError(
                f"Module path {entry.path!r} in {MODULES_YAML_REL.as_posix()} "
                f"must be normalized repo-relative POSIX ({norm!r})"
            )
        if entry.domain not in domain_ids:
            raise ExplorerExtractionError(
                f"Module {entry.path!r} references unknown domain {entry.domain!r}"
            )
        if entry.path in seen_paths:
            raise ExplorerExtractionError(f"Duplicate module path in taxonomy: {entry.path!r}")
        seen_paths.add(entry.path)

        abs_file = repo_root / entry.path
        if not abs_file.is_file():
            raise ExplorerExtractionError(
                f"Stale module path in {MODULES_YAML_REL.as_posix()}: {entry.path!r} does not exist"
            )

    # Verify 100% coverage of non-`__init__.py` Python modules under `forgecruise/`
    actual_py_modules = sorted(
        _to_repo_posix(p, repo_root)
        for p in (repo_root / "forgecruise").rglob("*.py")
        if p.name != "__init__.py"
    )
    missing_py = [mod for mod in actual_py_modules if mod not in seen_paths]
    if missing_py:
        raise ExplorerExtractionError(
            f"{MODULES_YAML_REL.as_posix()} is missing Python module(s): {missing_py}"
        )

    return taxonomy


# ----------------------------------------------------------------------
# Python & TypeScript AST + Test Symbol Extraction
# ----------------------------------------------------------------------


def _node_start_line(node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    if node.decorator_list:
        return min(node.lineno, *(dec.lineno for dec in node.decorator_list))
    return node.lineno


def _format_python_signature(node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    if isinstance(node, ast.ClassDef):
        if node.bases:
            bases = ", ".join(ast.unparse(base) for base in node.bases)
            return f"class {node.name}({bases}):"
        return f"class {node.name}:"

    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    args_str = ast.unparse(node.args)
    ret_str = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    sig = f"{prefix} {node.name}({args_str}){ret_str}:"
    return re.sub(r"\s+", " ", sig).strip()


def _is_protocol_class(node: ast.ClassDef) -> bool:
    for base in node.bases:
        if isinstance(base, ast.Name) and base.id == "Protocol":
            return True
        if isinstance(base, ast.Attribute) and base.attr == "Protocol":
            return True
    return False


def _resolve_python_internal_import(
    dotted: str,
    known_py_files: set[str],
) -> str | None:
    """Resolve a `forgecruise.*` dotted import path to a repo-relative `.py` file."""
    if not dotted.startswith("forgecruise"):
        return None
    parts = dotted.split(".")
    # Walk from full dotted path up to package level so `forgecruise.models.SpecKind` -> `models.py`
    for end in range(len(parts), 1, -1):
        sub = "/".join(parts[:end])
        file_candidate = f"{sub}.py"
        if file_candidate in known_py_files:
            return file_candidate
        init_candidate = f"{sub}/__init__.py"
        if init_candidate in known_py_files:
            return init_candidate
    return None


def _extract_python_file(
    file_path: Path,
    *,
    repo_root: Path,
    known_py_files: set[str],
    include_constants: bool = True,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Parse a Python source file with `ast` into module metadata and a symbol lookup map."""
    rel_path = _to_repo_posix(file_path, repo_root)
    source = file_path.read_text(encoding="utf-8")
    lines = source.splitlines()
    tree = ast.parse(source, filename=rel_path)

    imports_set: set[str] = set()
    rel_pkg_parts = rel_path.removesuffix(".py").split("/")[:-1]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                resolved = _resolve_python_internal_import(alias.name, known_py_files)
                if resolved and resolved != rel_path:
                    imports_set.add(resolved)
        elif isinstance(node, ast.ImportFrom):
            base_module = node.module or ""
            if node.level > 0:
                anchor = rel_pkg_parts[: max(0, len(rel_pkg_parts) - (node.level - 1))]
                full_base = ".".join([*anchor, *(base_module.split(".") if base_module else [])])
            else:
                full_base = base_module
            if not full_base.startswith("forgecruise"):
                continue

            matched_any_alias = False
            for alias in node.names:
                if alias.name == "*":
                    continue
                candidate = f"{full_base}.{alias.name}"
                resolved_alias = _resolve_python_internal_import(candidate, known_py_files)
                if (
                    resolved_alias
                    and resolved_alias != rel_path
                    and not resolved_alias.endswith("/__init__.py")
                ):
                    imports_set.add(resolved_alias)
                    matched_any_alias = True
            if not matched_any_alias:
                resolved_base = _resolve_python_internal_import(full_base, known_py_files)
                if resolved_base and resolved_base != rel_path:
                    imports_set.add(resolved_base)

    symbols: list[dict[str, Any]] = []
    symbol_index: dict[str, dict[str, Any]] = {}

    for stmt in tree.body:
        if isinstance(stmt, ast.ClassDef):
            cls_start = _node_start_line(stmt)
            cls_end = stmt.end_lineno or stmt.lineno
            cls_entry: dict[str, Any] = {
                "name": stmt.name,
                "qualified_name": stmt.name,
                "kind": "protocol" if _is_protocol_class(stmt) else "class",
                "start_line": cls_start,
                "end_line": cls_end,
                "signature": _format_python_signature(stmt),
                "docstring": (ast.get_docstring(stmt) or "").strip(),
            }
            symbols.append(cls_entry)
            symbol_index[stmt.name] = {**cls_entry, "file": rel_path, "language": "python"}

            for member in stmt.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    m_start = _node_start_line(member)
                    m_end = member.end_lineno or member.lineno
                    qname = f"{stmt.name}.{member.name}"
                    m_kind = (
                        "async_method" if isinstance(member, ast.AsyncFunctionDef) else "method"
                    )
                    m_entry: dict[str, Any] = {
                        "name": member.name,
                        "qualified_name": qname,
                        "kind": m_kind,
                        "start_line": m_start,
                        "end_line": m_end,
                        "signature": _format_python_signature(member),
                        "docstring": (ast.get_docstring(member) or "").strip(),
                    }
                    symbols.append(m_entry)
                    symbol_index[qname] = {**m_entry, "file": rel_path, "language": "python"}

        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            f_start = _node_start_line(stmt)
            f_end = stmt.end_lineno or stmt.lineno
            f_kind = "async_function" if isinstance(stmt, ast.AsyncFunctionDef) else "function"
            f_entry: dict[str, Any] = {
                "name": stmt.name,
                "qualified_name": stmt.name,
                "kind": f_kind,
                "start_line": f_start,
                "end_line": f_end,
                "signature": _format_python_signature(stmt),
                "docstring": (ast.get_docstring(stmt) or "").strip(),
            }
            symbols.append(f_entry)
            symbol_index[stmt.name] = {**f_entry, "file": rel_path, "language": "python"}

        elif include_constants and isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            target_names: list[str] = []
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        target_names.append(target.id)
            elif isinstance(stmt.target, ast.Name):
                target_names.append(stmt.target.id)

            for const_name in target_names:
                if const_name.isupper() and not const_name.startswith("_"):
                    c_end = stmt.end_lineno or stmt.lineno
                    symbol_index[const_name] = {
                        "name": const_name,
                        "qualified_name": const_name,
                        "kind": "constant",
                        "start_line": stmt.lineno,
                        "end_line": c_end,
                        "signature": lines[stmt.lineno - 1].strip()
                        if stmt.lineno <= len(lines)
                        else const_name,
                        "docstring": "",
                        "file": rel_path,
                        "language": "python",
                    }

    module_info: dict[str, Any] = {
        "path": rel_path,
        "language": "python",
        "loc": len(lines),
        "docstring": (ast.get_docstring(tree) or "").strip(),
        "imports": sorted(imports_set),
        "symbols": symbols,
    }
    return module_info, symbol_index


def _resolve_ts_relative_import(
    source_rel: str,
    specifier: str,
    known_ts_files: set[str],
) -> str | None:
    """Resolve a relative TS/TSX import specifier against known `web/src/` files."""
    base_dir = Path(source_rel).parent
    raw_target = (base_dir / specifier).as_posix()
    # Normalize `..` segments safely using posixpath
    norm_parts: list[str] = []
    for part in raw_target.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if norm_parts:
                norm_parts.pop()
        else:
            norm_parts.append(part)
    candidate_base = "/".join(norm_parts)
    candidates = [
        candidate_base,
        f"{candidate_base}.ts",
        f"{candidate_base}.tsx",
        f"{candidate_base}/index.ts",
        f"{candidate_base}/index.tsx",
    ]
    for cand in candidates:
        if cand in known_ts_files and cand != source_rel:
            return cand
    return None


def _strip_ts_line_comment(line: str) -> str:
    """Strip a trailing `//` comment while preserving `//` inside quoted string literals."""
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_quote is not None:
            if ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'", "`"):
            in_quote = ch
            continue
        if ch == "/" and idx + 1 < len(line) and line[idx + 1] == "/":
            return line[:idx]
    return line


def _estimate_ts_decl_end_line(lines: list[str], start_idx: int, kind: str) -> int:
    """Estimate end line (1-indexed) of an exported TS/TSX declaration via delimiter depth."""
    total = len(lines)
    first_line = lines[start_idx]
    if kind == "type" and "{" not in first_line:
        for idx in range(start_idx, min(total, start_idx + 20)):
            if ";" in _strip_ts_line_comment(lines[idx]):
                return idx + 1
        return start_idx + 1

    brace_depth = 0
    saw_open_brace = False
    is_function = kind == "function"
    paren_depth = 0
    saw_open_paren = False
    params_closed = not is_function

    for idx in range(start_idx, total):
        code_part = _strip_ts_line_comment(lines[idx])
        for ch in code_part:
            if is_function and not params_closed:
                if ch == "(":
                    saw_open_paren = True
                    paren_depth += 1
                elif ch == ")" and saw_open_paren:
                    paren_depth -= 1
                    if paren_depth == 0:
                        params_closed = True
                continue
            if ch == "{":
                saw_open_brace = True
                brace_depth += 1
            elif ch == "}":
                brace_depth -= 1
        if params_closed and saw_open_brace and brace_depth <= 0:
            return idx + 1
        if (
            params_closed
            and not saw_open_brace
            and idx >= start_idx
            and code_part.rstrip().endswith(";")
        ):
            return idx + 1
    return min(total, start_idx + 1)


def _extract_ts_file(
    file_path: Path,
    *,
    repo_root: Path,
    known_ts_files: set[str],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Scan a TypeScript/TSX file using zero-dependency regex + brace-depth analysis."""
    rel_path = _to_repo_posix(file_path, repo_root)
    source = file_path.read_text(encoding="utf-8")
    lines = source.splitlines()
    language: Literal["typescript", "tsx"] = "tsx" if file_path.suffix == ".tsx" else "typescript"

    imports_set: set[str] = set()
    for import_match in _TS_IMPORT_RE.finditer(source):
        specifier = import_match.group(1).strip()
        resolved = _resolve_ts_relative_import(rel_path, specifier, known_ts_files)
        if resolved:
            imports_set.add(resolved)

    symbols: list[dict[str, Any]] = []
    symbol_index: dict[str, dict[str, Any]] = {}

    for idx, line in enumerate(lines):
        decl_match = _TS_EXPORT_DECL_RE.match(line)
        if not decl_match:
            continue
        is_async, raw_kind, name = decl_match.group(1), decl_match.group(2), decl_match.group(3)
        start_line = idx + 1
        end_line = _estimate_ts_decl_end_line(lines, idx, raw_kind)
        kind = f"async_{raw_kind}" if is_async and raw_kind == "function" else raw_kind
        if raw_kind == "function" and language == "tsx" and name[0].isupper():
            kind = "component"
        sig = line.strip()
        entry: dict[str, Any] = {
            "name": name,
            "qualified_name": name,
            "kind": kind,
            "start_line": start_line,
            "end_line": end_line,
            "signature": sig,
            "docstring": "",
        }
        symbols.append(entry)
        symbol_index[name] = {**entry, "file": rel_path, "language": language}

    module_info: dict[str, Any] = {
        "path": rel_path,
        "language": language,
        "loc": len(lines),
        "docstring": "",
        "imports": sorted(imports_set),
        "symbols": symbols,
    }
    return module_info, symbol_index


def extract_codebase_ast(
    taxonomy: ModuleTaxonomyFile,
    repo_root: Path = REPO_ROOT,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    dict[str, dict[str, dict[str, Any]]],
]:
    """Extract Python/TS AST modules, dependency edges, domain summaries, and full symbol index.

    Returns `(domains_out, modules_out, edges_out, symbol_index_by_file)`.
    """
    py_files = sorted((repo_root / "forgecruise").rglob("*.py"))
    known_py_files = {_to_repo_posix(p, repo_root) for p in py_files}

    ts_files = sorted(
        p
        for p in (repo_root / "web" / "src").rglob("*")
        if p.is_file()
        and p.suffix in {".ts", ".tsx"}
        and p.name != "schema.d.ts"
        and not p.name.endswith(".test.ts")
        and not p.name.endswith(".test.tsx")
    )
    known_ts_files = {_to_repo_posix(p, repo_root) for p in ts_files}

    taxonomy_by_path = {entry.path: entry for entry in taxonomy.modules}
    symbol_index_by_file: dict[str, dict[str, dict[str, Any]]] = {}
    raw_modules: dict[str, dict[str, Any]] = {}

    for py_path in py_files:
        mod_info, sym_map = _extract_python_file(
            py_path,
            repo_root=repo_root,
            known_py_files=known_py_files,
        )
        symbol_index_by_file[mod_info["path"]] = sym_map
        if mod_info["path"] in taxonomy_by_path:
            raw_modules[mod_info["path"]] = mod_info

    for ts_path in ts_files:
        mod_info, sym_map = _extract_ts_file(
            ts_path,
            repo_root=repo_root,
            known_ts_files=known_ts_files,
        )
        symbol_index_by_file[mod_info["path"]] = sym_map
        if mod_info["path"] in taxonomy_by_path:
            raw_modules[mod_info["path"]] = mod_info

    # Index all Python tests under `tests/**/*.py` for `test_refs` verification
    test_py_files = sorted((repo_root / "tests").rglob("*.py"))
    for test_path in test_py_files:
        _, sym_map = _extract_python_file(
            test_path,
            repo_root=repo_root,
            known_py_files=known_py_files,
            include_constants=False,
        )
        symbol_index_by_file[_to_repo_posix(test_path, repo_root)] = sym_map

    # Also index frontend tests under `web/src/**/*.test.{ts,tsx}` if referenced
    for web_test_path in sorted((repo_root / "web" / "src").rglob("*.test.*")):
        if web_test_path.suffix in {".ts", ".tsx"}:
            _, sym_map = _extract_ts_file(
                web_test_path,
                repo_root=repo_root,
                known_ts_files=known_ts_files,
            )
            symbol_index_by_file[_to_repo_posix(web_test_path, repo_root)] = sym_map

    # Build cataloged module records + reverse imports + edge list
    catalog_paths = set(raw_modules.keys())
    imported_by: dict[str, set[str]] = {path: set() for path in catalog_paths}
    edges: list[dict[str, Any]] = []

    for src_path in sorted(catalog_paths):
        src_domain = taxonomy_by_path[src_path].domain
        # Filter imports to cataloged modules (collapse `pkg/__init__.py` if needed)
        clean_imports: list[str] = []
        for dst in raw_modules[src_path]["imports"]:
            if dst in catalog_paths:
                clean_imports.append(dst)
                imported_by[dst].add(src_path)
                dst_domain = taxonomy_by_path[dst].domain
                edges.append(
                    {
                        "from": src_path,
                        "to": dst,
                        "kind": "import",
                        "cross_domain": src_domain != dst_domain,
                    }
                )
        raw_modules[src_path]["imports"] = sorted(set(clean_imports))

    modules_out: list[dict[str, Any]] = []
    domain_module_counts: dict[str, int] = {dom.id: 0 for dom in taxonomy.domains}
    domain_loc_totals: dict[str, int] = {dom.id: 0 for dom in taxonomy.domains}

    for entry in sorted(taxonomy.modules, key=lambda item: item.path):
        extracted = raw_modules[entry.path]
        domain_module_counts[entry.domain] += 1
        domain_loc_totals[entry.domain] += int(extracted["loc"])
        modules_out.append(
            {
                "path": entry.path,
                "language": extracted["language"],
                "domain": entry.domain,
                "title_zh": entry.title_zh,
                "summary_zh": entry.summary_zh,
                "invariants_zh": list(entry.invariants_zh),
                "loc": extracted["loc"],
                "docstring": extracted["docstring"],
                "imports": extracted["imports"],
                "imported_by": sorted(imported_by[entry.path]),
                "symbols": extracted["symbols"],
            }
        )

    domains_out = [
        {
            "id": dom.id,
            "order": dom.order,
            "name_zh": dom.name_zh,
            "subtitle_zh": dom.subtitle_zh,
            "description_zh": dom.description_zh,
            "module_count": domain_module_counts[dom.id],
            "total_loc": domain_loc_totals[dom.id],
        }
        for dom in sorted(taxonomy.domains, key=lambda d: d.order)
    ]

    edges.sort(key=lambda e: (str(e["from"]), str(e["to"])))
    return domains_out, modules_out, edges, symbol_index_by_file


# ----------------------------------------------------------------------
# Pydantic Models, Config Schemas, CLI Tree & Read-Only API Introspection
# ----------------------------------------------------------------------


def _extract_field_constraints(field_info: Any) -> dict[str, Any]:
    """Extract Pydantic / annotated_types validation constraints into a clean dict."""
    constraints: dict[str, Any] = {}
    for meta in getattr(field_info, "metadata", ()):
        for attr in ("ge", "gt", "le", "lt", "min_length", "max_length", "pattern"):
            val = getattr(meta, attr, None)
            if val is not None:
                constraints[attr] = _json_safe(val)
    return constraints


def _extract_field_default(field_info: Any) -> tuple[bool, Any]:
    """Return `(is_required, json_safe_default)` for a Pydantic FieldInfo."""
    if field_info.default is not PydanticUndefined:
        return False, _json_safe(field_info.default)
    if field_info.default_factory is not None:
        factory = field_info.default_factory
        if factory is fc_models.utc_now_iso:
            return False, "<utc_now_iso()>"
        try:
            produced = factory()
        except TypeError:
            return False, "<factory>"
        return False, _json_safe(produced)
    return True, None


def _introspect_pydantic_model(
    cls: type[BaseModel],
    *,
    file_rel: str,
    symbol_index: dict[str, dict[str, Any]],
    env_by_field: Mapping[str, str] | None = None,
    local_override_fields: set[str] | None = None,
    spec_override_fields: set[str] | None = None,
) -> dict[str, Any]:
    sym = symbol_index.get(cls.__name__, {})
    fields_out: list[dict[str, Any]] = []
    for fname, finfo in cls.model_fields.items():
        required, default_val = _extract_field_default(finfo)
        field_record: dict[str, Any] = {
            "name": fname,
            "type": _format_type_annotation(finfo.annotation),
            "required": required,
            "default": default_val,
            "constraints": _extract_field_constraints(finfo),
            "description": finfo.description or "",
        }
        if env_by_field is not None:
            field_record["env_var"] = env_by_field.get(fname)
        if local_override_fields is not None:
            field_record["overridable_in_local"] = fname in local_override_fields
        if spec_override_fields is not None:
            field_record["overridable_in_spec"] = fname in spec_override_fields
        fields_out.append(field_record)

    bases = [
        base.__name__ for base in cls.__bases__ if base is not object and base is not BaseModel
    ]
    return {
        "name": cls.__name__,
        "kind": "model",
        "docstring": (inspect.getdoc(cls) or "").strip(),
        "file": file_rel,
        "start_line": int(sym.get("start_line", 1)),
        "end_line": int(sym.get("end_line", 1)),
        "bases": bases,
        "fields": fields_out,
    }


def _introspect_str_enum(
    cls: type[StrEnum],
    *,
    file_rel: str,
    symbol_index: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    sym = symbol_index.get(cls.__name__, {})
    return {
        "name": cls.__name__,
        "kind": "enum",
        "docstring": (inspect.getdoc(cls) or "").strip(),
        "file": file_rel,
        "start_line": int(sym.get("start_line", 1)),
        "end_line": int(sym.get("end_line", 1)),
        "values": [member.value for member in cls],
    }


def extract_models_catalog(
    symbol_index_by_file: dict[str, dict[str, dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Reflect all `StrEnum` and Pydantic `BaseModel` classes defined in `forgecruise/models.py`."""
    file_rel = "forgecruise/models.py"
    sym_map = symbol_index_by_file.get(file_rel, {})
    items: list[dict[str, Any]] = []

    for _, obj in inspect.getmembers(fc_models, inspect.isclass):
        if obj.__module__ != fc_models.__name__:
            continue
        if issubclass(obj, StrEnum) and obj is not StrEnum:
            items.append(_introspect_str_enum(obj, file_rel=file_rel, symbol_index=sym_map))
        elif issubclass(obj, BaseModel) and obj is not BaseModel:
            items.append(_introspect_pydantic_model(obj, file_rel=file_rel, symbol_index=sym_map))

    items.sort(key=lambda item: (int(item["start_line"]), str(item["name"])))
    return items


def extract_configs_catalog(
    symbol_index_by_file: dict[str, dict[str, dict[str, Any]]],
) -> dict[str, Any]:
    """Reflect config schemas, enums, override precedence layers, and env var overrides."""
    file_rel = "forgecruise/config.py"
    sym_map = symbol_index_by_file.get(file_rel, {})

    env_meta: dict[str, tuple[str | None, str, str]] = {
        "FORGECRUISE_RUNNER": (
            "runner",
            "project",
            "覆盖编码执行器后端（mock/codex/antigravity/orca）",
        ),
        "FORGECRUISE_SANDBOX": ("sandbox", "project", "覆盖隔离工作树沙箱后端（git/orca）"),
        "FORGECRUISE_REVIEW_RUNNER": ("review_runner", "project", "覆盖独立审查执行器后端"),
        "FORGECRUISE_HOST": (
            "host",
            "project",
            "覆盖代码托管平台适配器（local/github/gitlab/bitbucket）",
        ),
        "FORGECRUISE_ANTIGRAVITY_MODEL": (
            "antigravity_model",
            "project",
            "覆盖 Antigravity 编码模型",
        ),
        "FORGECRUISE_WORKSPACE": (None, "workspace", "显式指定多项目控制面工作区根目录"),
        "FORGECRUISE_PROJECT": (None, "workspace", "显式指定当前 CLI 目标项目 ID"),
        "FORGECRUISE_REPO_PATH": ("repo_path", "project", "覆写目标代码仓本机绝对路径"),
        "FORGECRUISE_OWNER": ("owner_filter", "project", "按负责人筛选认领与观测的 Spec"),
        "FORGECRUISE_WORKER_ROLE": (
            "worker_role",
            "project",
            "覆写工作节点角色（all/dispatch/converge）",
        ),
        "FORGECRUISE_HOST_ID": ("host_id", "project", "覆写当前执行主机的逻辑标识"),
        "FORGECRUISE_HANDOFF_MODE": (
            "handoff_mode",
            "project",
            "覆写跨机交接模式（none/git_state）",
        ),
        "FORGECRUISE_CODING_TIMEOUT_SEC": ("coding_timeout_sec", "project", "覆写单次编码超时秒数"),
        "FORGECRUISE_REVIEW_TIMEOUT_SEC": (
            "review_timeout_sec",
            "project",
            "覆写单次独立审查超时秒数",
        ),
        "FORGECRUISE_MAX_CODING_CONTINUATIONS": (
            "max_coding_continuations",
            "project",
            "覆写进展感知编码续跑上限",
        ),
        "FORGECRUISE_GITHUB_APP_PRIVATE_KEY": (
            None,
            "secret",
            "直接从内存环境变量提供 GitHub App 私钥",
        ),
        "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_B64": (
            None,
            "secret",
            "提供 Base64 编码的 GitHub App 私钥",
        ),
        "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_PATH": (
            "private_key_path",
            "secret",
            "覆写 GitHub App 私钥 PEM 文件路径",
        ),
    }

    env_by_field: dict[str, str] = {}
    env_overrides: list[dict[str, Any]] = []
    for attr_name in sorted(dir(fc_config)):
        if not attr_name.startswith("ENV_"):
            continue
        val = getattr(fc_config, attr_name)
        if not isinstance(val, str):
            continue
        target_field, scope, desc_zh = env_meta.get(val, (None, "project", f"环境变量覆盖 `{val}`"))
        if target_field:
            env_by_field[target_field] = val
        env_overrides.append(
            {
                "constant": attr_name,
                "env_var": val,
                "field": target_field,
                "scope": scope,
                "description_zh": desc_zh,
            }
        )

    local_override_fields = set(fc_config._LOCAL_GLOBAL_OVERRIDE_FIELDS) | set(
        fc_config._LOCAL_PROJECT_OVERRIDE_FIELDS
    )
    spec_override_fields = set(fc_models.SpecFrontmatter.model_fields.keys())

    config_enums: list[dict[str, Any]] = []
    config_schemas: list[dict[str, Any]] = []

    for _, obj in inspect.getmembers(fc_config, inspect.isclass):
        if obj.__module__ != fc_config.__name__:
            continue
        if issubclass(obj, StrEnum) and obj is not StrEnum:
            config_enums.append(_introspect_str_enum(obj, file_rel=file_rel, symbol_index=sym_map))
        elif issubclass(obj, BaseModel) and obj is not BaseModel:
            config_schemas.append(
                _introspect_pydantic_model(
                    obj,
                    file_rel=file_rel,
                    symbol_index=sym_map,
                    env_by_field=env_by_field,
                    local_override_fields=local_override_fields,
                    spec_override_fields=spec_override_fields,
                )
            )

    config_enums.sort(key=lambda item: (int(item["start_line"]), str(item["name"])))
    config_schemas.sort(key=lambda item: (int(item["start_line"]), str(item["name"])))

    precedence_layers = [
        {
            "rank": 1,
            "layer": "workspace.yaml",
            "path_pattern": ".forgecruise/workspace.yaml",
            "scope_zh": "多项目控制面全局默认值（团队共享、入库 Git）",
            "description_zh": (
                "为多项目工作区内所有注册仓库提供统一保护分支、保护路径、"
                "并发配额、审查策略与默认执行器。"
            ),
        },
        {
            "rank": 2,
            "layer": "config.yaml",
            "path_pattern": ".forgecruise/config.yaml 或 projects/<id>/project.yaml",
            "scope_zh": "单仓或单项目共享契约配置（入库 Git）",
            "description_zh": (
                "覆写项目级 `default_verify_cmd`、`protected_paths`、"
                "`protected_branches`、`host` 与并发参数。"
            ),
        },
        {
            "rank": 3,
            "layer": "local.yaml",
            "path_pattern": ".forgecruise/local.yaml",
            "scope_zh": "本机个人覆盖层（Git 忽略、不污染共享仓）",
            "description_zh": (
                "覆写本机 `sandbox`、`runner`、`review_runner`、`orca`、"
                "`repo_path` 与 `owner_filter` 等机器相关配置。"
            ),
        },
        {
            "rank": 4,
            "layer": "spec.md",
            "path_pattern": "specs/active/<ID>-<slug>/spec.md",
            "scope_zh": "单任务契约级覆盖（随 Spec 版本化）",
            "description_zh": (
                "按单个 Spec 精准指定 `verify_cmd`、`allowed_paths`、"
                "`coding_timeout_sec`、`review_timeout_sec` 与 `max_coding_continuations`。"
            ),
        },
        {
            "rank": 5,
            "layer": "env",
            "path_pattern": "FORGECRUISE_*",
            "scope_zh": "进程级环境变量最高优先级覆盖",
            "description_zh": (
                "在 CI、临时排障或守护进程启动时即时覆盖执行器、沙箱、"
                "超时或密钥路径，无需改动磁盘文件。"
            ),
        },
    ]

    return {
        "precedence_layers": precedence_layers,
        "env_overrides": env_overrides,
        "enums": config_enums,
        "schemas": config_schemas,
    }


def _inspect_callable_location(
    func: Any,
    *,
    repo_root: Path = REPO_ROOT,
) -> tuple[str, str, int, int]:
    """Return `(symbol_name, repo_rel_file, start_line, end_line)` for a Python callable."""
    unwrapped = inspect.unwrap(func)
    name = getattr(unwrapped, "__name__", str(unwrapped))
    src_file = inspect.getsourcefile(unwrapped)
    if src_file is None:
        return name, "", 1, 1
    try:
        rel_file = _to_repo_posix(Path(src_file), repo_root)
    except ValueError:
        mod_name = str(getattr(unwrapped, "__module__", "") or "")
        candidate = f"{mod_name.replace('.', '/')}.py" if mod_name else ""
        if candidate and (repo_root / candidate).is_file():
            rel_file = candidate
        else:
            rel_file = Path(src_file).name
    lines, start_line = inspect.getsourcelines(unwrapped)
    end_line = start_line + max(0, len(lines) - 1)
    return name, rel_file, start_line, end_line


def extract_cli_commands(repo_root: Path = REPO_ROOT) -> list[dict[str, Any]]:
    """Walk the live Typer/Click CLI command tree and return structured command metadata."""
    root_cmd = typer_main.get_command(cli_app)
    commands: list[dict[str, Any]] = []

    def _walk(cmd: Any, prefix: list[str]) -> None:
        sub_commands = getattr(cmd, "commands", None)
        if isinstance(sub_commands, dict):
            for sub_name in sorted(sub_commands.keys()):
                _walk(sub_commands[sub_name], [*prefix, sub_name])
            return

        full_command = " ".join(["forgecruise", *prefix])
        group = prefix[0] if len(prefix) > 1 else "root"
        callback = cmd.callback
        symbol, file_rel, start_line, end_line = (
            _inspect_callable_location(callback, repo_root=repo_root)
            if callback is not None
            else ("", "forgecruise/cli/main.py", 1, 1)
        )
        raw_help = (cmd.help or (inspect.getdoc(callback) if callback else "") or "").strip()
        summary = raw_help.splitlines()[0].strip() if raw_help else ""

        sig_params = inspect.signature(callback).parameters if callback is not None else {}
        options_out: list[dict[str, Any]] = []
        for param in cmd.params:
            if param.name == "help":
                continue
            param_names = list(param.opts) if param.opts else [param.name or ""]
            default_val: Any = None
            if param.default is not None and not callable(param.default):
                default_val = (
                    _scrub_text_paths(str(_json_safe(param.default)))
                    if isinstance(param.default, (Path, str))
                    else _json_safe(param.default)
                )
            param_kind = getattr(param, "param_type_name", "option")
            raw_type = getattr(param, "type", None)
            if raw_type is not None:
                type_label = str(getattr(raw_type, "name", str(raw_type)))
            elif param.name and param.name in sig_params:
                ann = sig_params[param.name].annotation
                type_label = (
                    _format_type_annotation(ann)
                    if ann is not inspect.Parameter.empty
                    else ("flag" if getattr(param, "is_flag", False) else "text")
                )
            else:
                type_label = "flag" if getattr(param, "is_flag", False) else "text"

            options_out.append(
                {
                    "name": param_names[0],
                    "flags": param_names,
                    "kind": "argument" if param_kind == "argument" else "option",
                    "type": type_label,
                    "required": bool(param.required),
                    "default": default_val,
                    "help": (getattr(param, "help", None) or "").strip(),
                }
            )

        commands.append(
            {
                "command": full_command,
                "group": group,
                "help": summary,
                "symbol": symbol,
                "file": file_rel,
                "start_line": start_line,
                "end_line": end_line,
                "options": options_out,
            }
        )

    _walk(root_cmd, [])
    commands.sort(key=lambda item: str(item["command"]))
    return commands


def extract_api_routes(repo_root: Path = REPO_ROOT) -> list[dict[str, Any]]:
    """Build an isolated FastAPI app and introspect all read-only `/api/*` routes."""
    with tempfile.TemporaryDirectory(prefix="fc-explorer-api-") as tmp:
        workspace = Path(tmp)
        cfg = ProjectConfig(project_name="forgecruise")
        save_config(workspace, cfg)
        FilesystemSpecStore(specs_root_path(workspace, cfg), repo_root=workspace).ensure_dirs()
        with RuntimeStore(runtime_db_path(workspace)) as store:
            app = create_app(workspace, store=store, web_dist_dir=workspace / "no-dist")
            routes_out: list[dict[str, Any]] = []

            for route in app.routes:
                if not isinstance(route, APIRoute):
                    continue
                if not route.path.startswith("/api/"):
                    continue

                methods = sorted(m for m in (route.methods or set()) if m != "HEAD")
                if any(m != "GET" for m in methods):
                    raise ExplorerExtractionError(
                        f"Non-read-only HTTP method(s) {methods} detected on {route.path}"
                    )

                handler_symbol, file_rel, start_line, end_line = _inspect_callable_location(
                    route.endpoint, repo_root=repo_root
                )
                doc = (inspect.getdoc(route.endpoint) or "").strip()
                summary = route.summary or (doc.splitlines()[0].strip() if doc else "")
                resp_model = (
                    _format_type_annotation(route.response_model)
                    if route.response_model is not None
                    else ("text/event-stream" if route.path == "/api/events" else "object")
                )

                params_out: list[dict[str, Any]] = []
                for param in [*route.dependant.path_params, *route.dependant.query_params]:
                    finfo = param.field_info
                    required, default_val = _extract_field_default(finfo)
                    param_in = "path" if param in route.dependant.path_params else "query"
                    params_out.append(
                        {
                            "name": param.name,
                            "in": param_in,
                            "type": _format_type_annotation(finfo.annotation),
                            "required": required,
                            "default": default_val,
                        }
                    )

                routes_out.append(
                    {
                        "method": methods[0] if methods else "GET",
                        "path": route.path,
                        "operation_id": route.operation_id or handler_symbol,
                        "summary": summary,
                        "response_model": resp_model,
                        "query_params": params_out,
                        "handler_symbol": handler_symbol,
                        "file": file_rel,
                        "start_line": start_line,
                        "end_line": end_line,
                        "read_only": True,
                    }
                )

            routes_out.sort(key=lambda item: (str(item["path"]), str(item["method"])))
            return routes_out


# ----------------------------------------------------------------------
# Dual-Granularity Tour Parser & Strict AST Anchor Resolver
# ----------------------------------------------------------------------


def parse_tour_markdown(tour_path: Path) -> TourDocument:
    """Parse a `docs/zh/tours/*.md` file (YAML frontmatter + Markdown body) into `TourDocument`."""
    raw_text = tour_path.read_text(encoding="utf-8")
    match = _FRONTMATTER_RE.match(raw_text)
    if not match:
        raise ExplorerExtractionError(
            f"Tour file {tour_path.as_posix()} must begin with a YAML frontmatter block (`---`)."
        )

    frontmatter_raw, body_raw = match.group(1), (match.group(2) or "").strip()
    parsed = yaml_mod.safe_load(frontmatter_raw)
    if not isinstance(parsed, dict):
        raise ExplorerExtractionError(
            f"Tour frontmatter in {tour_path.as_posix()} must be a YAML mapping."
        )

    payload = dict(parsed)
    payload["body_markdown"] = body_raw
    try:
        return TourDocument.model_validate(payload)
    except ValidationError as exc:
        raise ExplorerExtractionError(
            f"Schema validation failed for tour {tour_path.as_posix()}: {exc}"
        ) from exc


def resolve_code_anchor(
    anchor: CodeAnchor,
    *,
    symbol_index_by_file: dict[str, dict[str, dict[str, Any]]],
    repo_root: Path,
    context_label: str,
) -> ResolvedCodeAnchor:
    """Resolve a single `CodeAnchor` against the live AST index and extract a verbatim snippet."""
    norm_file = _normalize_rel_posix(anchor.file)
    abs_file = repo_root / norm_file
    if not abs_file.is_file():
        raise ExplorerExtractionError(
            f"{context_label}: referenced file {anchor.file!r} does not exist."
        )

    file_symbols = symbol_index_by_file.get(norm_file)
    if file_symbols is None:
        raise ExplorerExtractionError(
            f"{context_label}: file {norm_file!r} is not indexed in the AST/test symbol index."
        )

    sym_entry = file_symbols.get(anchor.symbol)
    if sym_entry is None:
        available = sorted(file_symbols.keys())[:10]
        raise ExplorerExtractionError(
            f"{context_label}: symbol {anchor.symbol!r} not found in {norm_file!r} "
            f"(sample available symbols: {available})."
        )

    all_lines = abs_file.read_text(encoding="utf-8").splitlines()
    total_lines = len(all_lines)
    start_line = int(sym_entry["start_line"])
    end_line = int(sym_entry["end_line"])

    snippet_start = max(1, start_line - anchor.context_lines)
    raw_snippet_end = min(total_lines, end_line + anchor.context_lines)
    truncated = False
    if raw_snippet_end - snippet_start + 1 > MAX_SNIPPET_LINES:
        snippet_end = snippet_start + MAX_SNIPPET_LINES - 1
        truncated = True
    else:
        snippet_end = raw_snippet_end

    snippet = "\n".join(all_lines[snippet_start - 1 : snippet_end])
    language_val = sym_entry["language"]
    if language_val not in ("python", "typescript", "tsx"):
        language_val = "python"

    return ResolvedCodeAnchor(
        file=norm_file,
        symbol=anchor.symbol,
        label=anchor.label,
        context_lines=anchor.context_lines,
        start_line=start_line,
        end_line=end_line,
        snippet_start_line=snippet_start,
        snippet_end_line=snippet_end,
        language=language_val,
        signature=str(sym_entry.get("signature", "")),
        snippet=snippet,
        truncated=truncated,
    )


def resolve_tour_document(
    tour: TourDocument,
    *,
    source_path: str,
    symbol_index_by_file: dict[str, dict[str, dict[str, Any]]],
    repo_root: Path = REPO_ROOT,
) -> dict[str, Any]:
    """Validate graph topology and AST-resolve every Level 1 & Level 2 anchor in `tour`."""
    node_ids: set[str] = set()
    for node in tour.graph.nodes:
        if node.id in node_ids:
            raise ExplorerExtractionError(
                f"Tour {tour.id!r} ({source_path}): duplicate graph node ID {node.id!r}."
            )
        node_ids.add(node.id)

    edge_ids: set[str] = set()
    for edge in tour.graph.edges:
        if edge.id in edge_ids:
            raise ExplorerExtractionError(
                f"Tour {tour.id!r} ({source_path}): duplicate graph edge ID {edge.id!r}."
            )
        if edge.from_node not in node_ids or edge.to not in node_ids:
            raise ExplorerExtractionError(
                f"Tour {tour.id!r} ({source_path}): graph edge {edge.id!r} references "
                f"unknown node(s) ({edge.from_node!r} -> {edge.to!r})."
            )
        edge_ids.add(edge.id)

    seen_step_ids: set[str] = set()
    resolved_steps: list[dict[str, Any]] = []

    for step in tour.steps:
        if step.id in seen_step_ids:
            raise ExplorerExtractionError(
                f"Tour {tour.id!r} ({source_path}): duplicate step ID {step.id!r}."
            )
        seen_step_ids.add(step.id)

        for nid in step.active_nodes:
            if nid not in node_ids:
                raise ExplorerExtractionError(
                    f"Tour {tour.id!r} ({source_path}), step {step.id!r}: "
                    f"active_nodes references unknown node {nid!r}."
                )
        for eid in step.active_edges:
            if eid not in edge_ids:
                raise ExplorerExtractionError(
                    f"Tour {tour.id!r} ({source_path}), step {step.id!r}: "
                    f"active_edges references unknown edge {eid!r}."
                )

        step_code_refs = [
            resolve_code_anchor(
                anchor,
                symbol_index_by_file=symbol_index_by_file,
                repo_root=repo_root,
                context_label=f"Tour {tour.id!r} ({source_path}) step {step.id!r} code_ref",
            ).model_dump(mode="json")
            for anchor in step.code_refs
        ]
        step_test_refs = [
            resolve_code_anchor(
                anchor,
                symbol_index_by_file=symbol_index_by_file,
                repo_root=repo_root,
                context_label=f"Tour {tour.id!r} ({source_path}) step {step.id!r} test_ref",
            ).model_dump(mode="json")
            for anchor in step.test_refs
        ]

        seen_dd_ids: set[str] = set()
        resolved_deep_dives: list[dict[str, Any]] = []
        for dd in step.deep_dives:
            if dd.id in seen_dd_ids:
                raise ExplorerExtractionError(
                    f"Tour {tour.id!r} ({source_path}), step {step.id!r}: "
                    f"duplicate deep_dive ID {dd.id!r}."
                )
            seen_dd_ids.add(dd.id)

            extra_node_ids: set[str] = set()
            for enode in dd.extra_nodes:
                if enode.id in extra_node_ids or enode.id in node_ids:
                    raise ExplorerExtractionError(
                        f"Tour {tour.id!r} ({source_path}), step {step.id!r}, "
                        f"deep_dive {dd.id!r}: duplicate extra_node ID {enode.id!r}."
                    )
                extra_node_ids.add(enode.id)

            valid_dd_nodes = node_ids | extra_node_ids
            extra_edge_ids: set[str] = set()
            for eedge in dd.extra_edges:
                if eedge.id in extra_edge_ids or eedge.id in edge_ids:
                    raise ExplorerExtractionError(
                        f"Tour {tour.id!r} ({source_path}), step {step.id!r}, "
                        f"deep_dive {dd.id!r}: duplicate extra_edge ID {eedge.id!r}."
                    )
                if eedge.from_node not in valid_dd_nodes or eedge.to not in valid_dd_nodes:
                    raise ExplorerExtractionError(
                        f"Tour {tour.id!r} ({source_path}), step {step.id!r}, "
                        f"deep_dive {dd.id!r}: extra_edge {eedge.id!r} references unknown "
                        f"node(s) ({eedge.from_node!r} -> {eedge.to!r})."
                    )
                extra_edge_ids.add(eedge.id)

            dd_code_refs = [
                resolve_code_anchor(
                    anchor,
                    symbol_index_by_file=symbol_index_by_file,
                    repo_root=repo_root,
                    context_label=(
                        f"Tour {tour.id!r} ({source_path}) step {step.id!r} "
                        f"deep_dive {dd.id!r} code_ref"
                    ),
                ).model_dump(mode="json")
                for anchor in dd.code_refs
            ]
            dd_test_refs = [
                resolve_code_anchor(
                    anchor,
                    symbol_index_by_file=symbol_index_by_file,
                    repo_root=repo_root,
                    context_label=(
                        f"Tour {tour.id!r} ({source_path}) step {step.id!r} "
                        f"deep_dive {dd.id!r} test_ref"
                    ),
                ).model_dump(mode="json")
                for anchor in dd.test_refs
            ]

            resolved_deep_dives.append(
                {
                    "id": dd.id,
                    "title": dd.title,
                    "explanation": dd.explanation,
                    "extra_nodes": [n.model_dump(mode="json") for n in dd.extra_nodes],
                    "extra_edges": [
                        e.model_dump(mode="json", by_alias=True) for e in dd.extra_edges
                    ],
                    "code_refs": dd_code_refs,
                    "test_refs": dd_test_refs,
                }
            )

        resolved_steps.append(
            {
                "id": step.id,
                "title": step.title,
                "summary": step.summary,
                "why": step.why,
                "active_nodes": list(step.active_nodes),
                "active_edges": list(step.active_edges),
                "boundary_tags": list(step.boundary_tags),
                "code_refs": step_code_refs,
                "test_refs": step_test_refs,
                "deep_dives": resolved_deep_dives,
            }
        )

    return {
        "id": tour.id,
        "order": tour.order,
        "title": tour.title,
        "subtitle": tour.subtitle,
        "category": tour.category,
        "estimated_minutes": tour.estimated_minutes,
        "entry_trigger": tour.entry_trigger,
        "related_trace_id": tour.related_trace_id,
        "source_path": source_path,
        "graph": {
            "nodes": [n.model_dump(mode="json") for n in tour.graph.nodes],
            "edges": [e.model_dump(mode="json", by_alias=True) for e in tour.graph.edges],
        },
        "steps": resolved_steps,
        "body_markdown": tour.body_markdown,
    }


def load_and_verify_tours(
    tours_dir: Path,
    *,
    symbol_index_by_file: dict[str, dict[str, dict[str, Any]]],
    repo_root: Path = REPO_ROOT,
    require_tours: bool = False,
) -> list[dict[str, Any]]:
    """Parse and strictly AST-verify all `*.md` tour documents in `tours_dir`."""
    tour_files = sorted(tours_dir.glob("*.md")) if tours_dir.is_dir() else []
    if not tour_files:
        if require_tours:
            raise ExplorerExtractionError(
                f"--require-tours specified, but no tour Markdown files exist in {tours_dir.name}/."
            )
        return []

    seen_tour_ids: set[str] = set()
    resolved_tours: list[dict[str, Any]] = []
    for tour_file in tour_files:
        doc = parse_tour_markdown(tour_file)
        if doc.id in seen_tour_ids:
            raise ExplorerExtractionError(f"Duplicate tour ID {doc.id!r} in {tour_file.name}.")
        seen_tour_ids.add(doc.id)

        try:
            rel_source = _to_repo_posix(tour_file, repo_root)
        except ValueError:
            rel_source = tour_file.name

        resolved_tours.append(
            resolve_tour_document(
                doc,
                source_path=rel_source,
                symbol_index_by_file=symbol_index_by_file,
                repo_root=repo_root,
            )
        )

    resolved_tours.sort(key=lambda t: (int(t["order"]), str(t["id"])))
    return resolved_tours


# ----------------------------------------------------------------------
# Real Execution Trace Recorder (4 Golden Traces)
# ----------------------------------------------------------------------


def _trace_git_env(home_dir: Path | None = None) -> dict[str, str]:
    """Return a minimal isolated Git environment immune to caller `GIT_*` repo overrides."""
    env: dict[str, str] = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_DATE": _GIT_FIXED_DATE,
        "GIT_COMMITTER_DATE": _GIT_FIXED_DATE,
        "GIT_TERMINAL_PROMPT": "0",
    }
    if home_dir is not None:
        env["HOME"] = str(home_dir)
    return env


def _run_trace_git(repo_dir: Path, *args: str, home_dir: Path | None = None) -> str:
    resolved_home = home_dir or (repo_dir.parent / ".trace-git-home")
    resolved_home.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            "/usr/bin/git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "gc.auto=0",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "tag.gpgsign=false",
            *args,
        ],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
        env=_trace_git_env(resolved_home),
    )
    return proc.stdout.strip()


def _init_trace_repo(repo_dir: Path, *, branches: Iterable[str] = ()) -> Path:
    """Initialize a clean deterministic local Git repository for a Golden Trace scenario."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    home_dir = repo_dir.parent / ".trace-git-home"
    home_dir.mkdir(parents=True, exist_ok=True)
    _run_trace_git(repo_dir, "init", "-b", "main", home_dir=home_dir)
    toplevel = Path(_run_trace_git(repo_dir, "rev-parse", "--show-toplevel", home_dir=home_dir))
    if toplevel.resolve() != repo_dir.resolve():
        raise ExplorerExtractionError(
            f"Isolated trace git root mismatch: expected {repo_dir.resolve()}, got {toplevel}"
        )
    _run_trace_git(repo_dir, "config", "user.name", "ForgeCruise Explorer", home_dir=home_dir)
    _run_trace_git(
        repo_dir, "config", "user.email", "explorer@forgecruise.local", home_dir=home_dir
    )
    _run_trace_git(repo_dir, "config", "gc.auto", "0", home_dir=home_dir)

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
    (repo_dir / ".gitignore").write_text(".forgecruise/state/\n__pycache__/\n", encoding="utf-8")

    _run_trace_git(repo_dir, "add", ".", home_dir=home_dir)
    _run_trace_git(
        repo_dir, "commit", "-m", "chore: bootstrap trace fixture repo", home_dir=home_dir
    )
    for branch in branches:
        _run_trace_git(repo_dir, "branch", branch, home_dir=home_dir)
    return repo_dir


def _deterministic_step_duration_ms(
    kind: StepKind,
    raw_duration_ms: int,
    *,
    has_poc_or_skeptic: bool = False,
) -> int:
    """Keep deterministic MockRunner durations and stabilize wall-clock subprocess jitter."""
    if kind in {StepKind.CODING, StepKind.AUTOFIX}:
        return max(10, raw_duration_ms)
    if kind == StepKind.REVIEW:
        return 68 if has_poc_or_skeptic else 25
    fixed_by_kind: dict[StepKind, int] = {
        StepKind.PATH_CHECK: 8,
        StepKind.PR_SYNC: 12,
        StepKind.VERIFY: 35,
        StepKind.MERGE: 18,
        StepKind.RECOVERY: 10,
    }
    return fixed_by_kind.get(kind, 15)


def _compute_causal_event_offset(
    ev: Any,
    *,
    run_entry: dict[str, Any] | None,
    run_steps: list[dict[str, Any]],
    step_cursors: dict[tuple[str, str], int],
    total_duration_ms: int,
) -> int:
    """Map an emitted event onto its run's causal logical step timeline."""
    etype = str(ev.event_type)
    if etype == "scheduler.deferred":
        return min(10, total_duration_ms)
    if run_entry is None:
        return 0

    run_start = int(run_entry["offset_ms"])
    run_end = int(run_entry["end_offset_ms"])
    run_id = str(run_entry["id"])

    def _next_step(kind: str) -> dict[str, Any] | None:
        matches = [s for s in run_steps if s["kind"] == kind]
        if not matches:
            return None
        key = (run_id, kind)
        idx = step_cursors.get(key, 0)
        chosen = matches[min(idx, len(matches) - 1)]
        step_cursors[key] = idx + 1
        return chosen

    def _latest_step(kind: str) -> dict[str, Any] | None:
        matches = [s for s in run_steps if s["kind"] == kind]
        if not matches:
            return None
        key = (run_id, kind)
        idx = max(0, step_cursors.get(key, 1) - 1)
        return matches[min(idx, len(matches) - 1)]

    if etype == "run.started":
        return run_start
    if etype == "run.phase_changed":
        phase = str((ev.payload or {}).get("phase", ""))
        if phase == "in_review":
            step = _next_step("review")
            return int(step["offset_ms"]) if step else run_start
        if phase == "auto_fixing":
            step = _next_step("autofix")
            return int(step["offset_ms"]) if step else run_start
        if phase == "verifying":
            step = _next_step("verify")
            return int(step["offset_ms"]) if step else run_start
        if phase == "merging":
            step = _latest_step("merge") or _next_step("merge")
            return int(step["offset_ms"]) if step else run_end
        return run_start
    if etype == "review.skeptic_verified":
        step = _latest_step("review")
        if step is None:
            return run_start
        return min(int(step["end_offset_ms"]), int(step["offset_ms"]) + 20)
    if etype == "review.poc_verified":
        step = _latest_step("review")
        if step is None:
            return run_start
        return min(int(step["end_offset_ms"]), int(step["offset_ms"]) + 45)
    if etype == "run.merge_queued":
        step = _next_step("merge")
        return int(step["offset_ms"]) if step else run_end
    if etype == "run.merge_reverified":
        verifies = [s for s in run_steps if s["kind"] == "verify"]
        if verifies:
            return int(verifies[-1]["end_offset_ms"])
        step = _latest_step("merge")
        return max(run_start, int(step["offset_ms"]) - 2) if step else run_end
    if etype in {"run.merged", "run.needs_human"}:
        return run_end
    return run_start


def _normalize_trace_snapshot(
    *,
    trace_id: str,
    title_zh: str,
    subtitle_zh: str,
    scenario_summary_zh: str,
    tmp_root: Path,
    repo_dir: Path,
    store: RuntimeStore,
    spec_store: FilesystemSpecStore,
    expected_spec_order: list[str] | None = None,
    parallel_waves: list[list[str]] | None = None,
) -> dict[str, Any]:
    """Serialize real SQLite `runs`, `timeline_steps`, `review_findings`, `events`, and gates.

    Normalizes ephemeral UUIDs, temp directory paths, commit SHAs, and wall-clock timestamps
    into deterministic causal relative `offset_ms` timelines with zero absolute host paths.
    """
    raw_runs = store.list_runs(limit=100)
    if expected_spec_order:
        order_idx = {sid: idx for idx, sid in enumerate(expected_spec_order)}
        raw_runs.sort(key=lambda r: (order_idx.get(r.spec_id, 999), r.spec_id, r.id))
    else:
        raw_runs.sort(key=lambda r: (r.spec_id, r.id))

    run_id_map: dict[str, str] = {}
    step_id_map: dict[str, str] = {}
    finding_id_map: dict[str, str] = {}
    sha_map: dict[str, str] = {}

    for idx, run in enumerate(raw_runs, start=1):
        run_id_map[run.id] = f"{trace_id}-run-{idx}"
        for raw_sha in (run.base_sha, run.head_sha, run.merge_sha):
            if raw_sha and raw_sha not in sha_map:
                sha_map[raw_sha] = f"commit-{len(sha_map) + 1:03d}"

    # Pre-register step & finding ID mappings deterministically
    details_by_raw_id: dict[str, Any] = {}
    step_counter = 0
    finding_counter = 0
    for run in raw_runs:
        detail = store.get_run_detail(run.id)
        if detail is None:
            continue
        details_by_raw_id[run.id] = detail
        for step in detail.steps:
            step_counter += 1
            step_id_map[step.id] = f"{trace_id}-step-{step_counter}"
        for finding in detail.findings:
            finding_counter += 1
            finding_id_map[finding.id] = f"{trace_id}-finding-{finding_counter}"

    base_replacements: list[tuple[str, str]] = [
        (str(repo_dir.resolve()), "<workspace>/repo"),
        (str(tmp_root.resolve()), "<workspace>"),
    ]
    for raw_fid, norm_fid in sorted(finding_id_map.items(), key=lambda kv: -len(kv[0])):
        base_replacements.append((raw_fid, norm_fid))
    for raw_sid, norm_sid in sorted(step_id_map.items(), key=lambda kv: -len(kv[0])):
        base_replacements.append((raw_sid, norm_sid))
    for raw_rid, norm_rid in sorted(run_id_map.items(), key=lambda kv: -len(kv[0])):
        base_replacements.append((raw_rid, norm_rid))

    def _clean(value: Any) -> Any:
        if isinstance(value, str):
            return _scrub_text_paths(value, replacements=base_replacements, sha_map=sha_map)
        if isinstance(value, list):
            return [_clean(item) for item in value]
        if isinstance(value, dict):
            return {str(k): _clean(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
        return _json_safe(value)

    runs_out: list[dict[str, Any]] = []
    timeline_steps_out: list[dict[str, Any]] = []
    review_findings_out: list[dict[str, Any]] = []
    steps_by_norm_run_id: dict[str, list[dict[str, Any]]] = {}

    # Determine wave-based start offsets (parallel waves overlap; sequential runs advance)
    wave_by_spec: dict[str, int] = {}
    if parallel_waves:
        for w_idx, wave_specs in enumerate(parallel_waves):
            for sid in wave_specs:
                wave_by_spec[sid] = w_idx

    wave_start_ms: dict[int, int] = {0: 0}
    wave_max_end_ms: dict[int, int] = {}
    branch_merge_tail_ms: dict[str, int] = {}
    seq_cursor_ms = 0

    for run in raw_runs:
        detail = details_by_raw_id[run.id]
        norm_run_id = run_id_map[run.id]

        if parallel_waves and run.spec_id in wave_by_spec:
            w_idx = wave_by_spec[run.spec_id]
            if w_idx not in wave_start_ms:
                prev_end = max(
                    (wave_max_end_ms.get(i, 0) for i in range(w_idx)),
                    default=0,
                )
                wave_start_ms[w_idx] = prev_end + 10
            run_start_offset = wave_start_ms[w_idx]
        else:
            run_start_offset = seq_cursor_ms

        run_cursor = run_start_offset
        coding_ms = 0
        review_ms = 0
        autofix_ms = 0
        verify_ms = 0
        run_steps_list: list[dict[str, Any]] = []

        for step in detail.steps:
            has_poc_or_skeptic = "Skeptic" in step.output_excerpt or "PoC" in step.output_excerpt
            dur = _deterministic_step_duration_ms(
                step.kind,
                step.duration_ms,
                has_poc_or_skeptic=has_poc_or_skeptic,
            )
            if parallel_waves and step.kind == StepKind.MERGE:
                prior_merge_end = branch_merge_tail_ms.get(run.target_branch, 0)
                if prior_merge_end > run_cursor:
                    run_cursor = prior_merge_end
            step_start_offset = run_cursor
            step_end_offset = run_cursor + dur
            run_cursor = step_end_offset
            if step.kind == StepKind.MERGE:
                branch_merge_tail_ms[run.target_branch] = max(
                    branch_merge_tail_ms.get(run.target_branch, 0), step_end_offset
                )

            if step.kind == StepKind.CODING:
                coding_ms += dur
            elif step.kind == StepKind.REVIEW:
                review_ms += dur
            elif step.kind == StepKind.AUTOFIX:
                autofix_ms += dur
            elif step.kind == StepKind.VERIFY:
                verify_ms += dur

            step_dict = {
                "id": step_id_map[step.id],
                "run_id": norm_run_id,
                "spec_id": run.spec_id,
                "round_num": step.round_num,
                "kind": step.kind.value,
                "status": step.status.value,
                "summary": _clean(step.summary),
                "duration_ms": dur,
                "offset_ms": step_start_offset,
                "end_offset_ms": step_end_offset,
                "output_excerpt": _clean(step.output_excerpt),
                "diff_excerpt": _clean(step.diff_excerpt),
                "lessons_injected": list(step.lessons_injected),
            }
            timeline_steps_out.append(step_dict)
            run_steps_list.append(step_dict)

        steps_by_norm_run_id[norm_run_id] = run_steps_list

        for finding in detail.findings:
            review_findings_out.append(
                {
                    "id": finding_id_map[finding.id],
                    "run_id": norm_run_id,
                    "spec_id": run.spec_id,
                    "round_num": finding.round_num,
                    "severity": finding.severity.value,
                    "original_severity": (
                        finding.original_severity.value if finding.original_severity else None
                    ),
                    "category": finding.category,
                    "file_path": finding.file_path,
                    "line": finding.line,
                    "title": _clean(finding.title),
                    "detail": _clean(finding.detail),
                    "disposition": finding.disposition.value,
                    "disposition_reason": _clean(finding.disposition_reason),
                    "origin_finding_id": (
                        finding_id_map.get(finding.origin_finding_id, finding.origin_finding_id)
                        if finding.origin_finding_id
                        else None
                    ),
                    "poc_status": finding.poc_status,
                    "poc_test_excerpt": _clean(finding.poc_test_excerpt),
                }
            )

        run_end_offset = run_cursor
        if parallel_waves and run.spec_id in wave_by_spec:
            w_idx = wave_by_spec[run.spec_id]
            wave_max_end_ms[w_idx] = max(wave_max_end_ms.get(w_idx, 0), run_end_offset)
        else:
            seq_cursor_ms = run_end_offset + 10

        runs_out.append(
            {
                "id": norm_run_id,
                "spec_id": run.spec_id,
                "phase": run.phase.value,
                "stage": run.stage.value,
                "branch_name": run.branch_name,
                "target_branch": run.target_branch,
                "worktree_path": f".forgecruise/state/worktrees/{run.spec_id}",
                "base_sha": _clean(run.base_sha) if run.base_sha else None,
                "head_sha": _clean(run.head_sha) if run.head_sha else None,
                "merge_sha": _clean(run.merge_sha) if run.merge_sha else None,
                "autofix_round": run.autofix_round,
                "max_autofix_rounds": run.max_autofix_rounds,
                "pr_number": run.pr_number,
                "pr_url": _clean(run.pr_url) if run.pr_url else None,
                "pr_approved": run.pr_approved,
                "needs_human_gate": run.needs_human_gate.value if run.needs_human_gate else None,
                "status_reason": _clean(run.status_reason),
                "suggested_cli": _clean(run.suggested_cli) if run.suggested_cli else None,
                "lessons_used": list(run.lessons_used),
                "changed_files": list(run.changed_files),
                "coding_ms": coding_ms,
                "review_ms": review_ms,
                "autofix_ms": autofix_ms,
                "verify_ms": verify_ms,
                "offset_ms": run_start_offset,
                "end_offset_ms": run_end_offset,
            }
        )

    total_duration_ms = max((int(r["end_offset_ms"]) for r in runs_out), default=0)
    run_by_norm_id = {str(r["id"]): r for r in runs_out}
    run_by_spec_id = {str(r["spec_id"]): r for r in runs_out}

    raw_events = store.list_events(since_id=0, limit=500)
    step_cursors: dict[tuple[str, str], int] = {}
    enriched_events: list[tuple[int, int, int, int, Any]] = []
    event_priority_map: dict[str, int] = {
        "run.started": 10,
        "scheduler.deferred": 15,
        "run.phase_changed": 20,
        "review.skeptic_verified": 25,
        "review.poc_verified": 30,
        "run.merge_reverified": 35,
        "run.merge_queued": 40,
        "run.merged": 50,
        "run.needs_human": 50,
    }
    spec_rank = (
        {sid: idx for idx, sid in enumerate(expected_spec_order)} if expected_spec_order else {}
    )

    for ev in raw_events:
        ev_norm_rid: str | None = run_id_map.get(ev.run_id, ev.run_id) if ev.run_id else None
        run_entry = (
            run_by_norm_id.get(ev_norm_rid)
            if ev_norm_rid
            else (run_by_spec_id.get(ev.spec_id) if ev.spec_id else None)
        )
        run_steps = steps_by_norm_run_id.get(str(run_entry["id"]), []) if run_entry else []
        ev_offset = _compute_causal_event_offset(
            ev,
            run_entry=run_entry,
            run_steps=run_steps,
            step_cursors=step_cursors,
            total_duration_ms=total_duration_ms,
        )
        ev_prio = event_priority_map.get(str(ev.event_type), 30)
        enriched_events.append(
            (ev_offset, ev_prio, spec_rank.get(ev.spec_id or "", 999), int(ev.id), ev)
        )

    if parallel_waves:
        # Multi-threaded concurrent traces sort by causal logical timestamp & event priority
        enriched_events.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    else:
        # Single-threaded traces preserve exact SQLite WAL emission order with monotonic timestamps
        monotone_offset = 0
        fixed_enriched: list[tuple[int, int, int, int, Any]] = []
        for ev_offset, ev_prio, s_rank, ev_id, ev in enriched_events:
            clamped = max(monotone_offset, min(total_duration_ms, ev_offset))
            monotone_offset = clamped
            fixed_enriched.append((clamped, ev_prio, s_rank, ev_id, ev))
        enriched_events = fixed_enriched

    events_out: list[dict[str, Any]] = []
    for idx, (ev_offset, _prio, _s_rank, _ev_id, ev) in enumerate(enriched_events, start=1):
        final_offset = total_duration_ms if idx == len(enriched_events) else ev_offset
        events_out.append(
            {
                "seq": idx,
                "event_type": ev.event_type,
                "spec_id": ev.spec_id,
                "run_id": run_id_map.get(ev.run_id, ev.run_id) if ev.run_id else None,
                "message": _clean(ev.message),
                "payload": _clean(ev.payload),
                "offset_ms": final_offset,
            }
        )

    spec_views = store.build_spec_views(spec_store.list_specs())
    spec_views.sort(key=lambda sv: sv.id)
    spec_gates_out = [
        {
            "spec_id": sv.id,
            "title": sv.title,
            "kind": sv.kind.value,
            "status": sv.status.value,
            "target_branch": sv.target_branch,
            "archived": sv.archived,
            "active_gate": sv.active_gate.value if sv.active_gate else None,
            "gate_reason": _clean(sv.gate_reason),
            "suggested_cli": _clean(sv.suggested_cli) if sv.suggested_cli else None,
            "pr_number": sv.pr_number,
            "latest_run_id": (
                run_id_map.get(sv.latest_run_id, sv.latest_run_id) if sv.latest_run_id else None
            ),
            "latest_run_phase": sv.latest_run_phase.value if sv.latest_run_phase else None,
        }
        for sv in spec_views
    ]

    return {
        "id": trace_id,
        "title_zh": title_zh,
        "subtitle_zh": subtitle_zh,
        "scenario_summary_zh": scenario_summary_zh,
        "timing_mode": "synthetic_causal",
        "total_duration_ms": total_duration_ms,
        "runs": runs_out,
        "timeline_steps": timeline_steps_out,
        "review_findings": review_findings_out,
        "events": events_out,
        "spec_gates": spec_gates_out,
    }


def _record_trace_zero_touch() -> dict[str, Any]:
    """Trace 1: Single Spec autonomous loop with active Lesson injected ONLY into coding."""
    with tempfile.TemporaryDirectory(prefix="fc-explorer-trace1-") as tmp:
        tmp_root = Path(tmp)
        repo = _init_trace_repo(tmp_root / "repo", branches=["feat/stream"])
        cfg = ProjectConfig(
            project_name="explorer-demo",
            default_branch="main",
            default_verify_cmd=(
                'python3 -c "from app.service import greet; '
                "assert greet('world') == 'hello world'\""
            ),
        )
        save_config(repo, cfg)
        spec_store = FilesystemSpecStore(specs_root_path(repo, cfg), repo_root=repo)
        spec_store.ensure_dirs()

        lesson_store = FilesystemLessonStore(specs_root_path(repo, cfg) / "lessons")
        lesson_store.save_lesson(
            Lesson(
                id="LES-001",
                title="Keep greeting helpers pure and typed",
                status=LessonStatus.ACTIVE,
                path_globs=["app/**"],
                cue="Editing functions under app/",
                guidance="Always preserve explicit type annotations and pure return values.",
            )
        )
        injector = LessonInjector(lesson_store)

        runner = MockRunner(
            {
                "FIX-001": MockScenario(
                    initial_files={
                        "app/service.py": (
                            'def greet(name: str) -> str:\n    return f"hello {name.strip()}"\n'
                        )
                    },
                    coding_duration_ms=45,
                    review_duration_ms=25,
                )
            }
        )

        with RuntimeStore(runtime_db_path(repo)) as store:
            sandbox = GitWorktreeSandbox(
                repo,
                protected_paths=cfg.protected_paths,
                prepend_worktree_pythonpath=True,
            )
            host = LocalGitAdapter(repo, store)
            engine = WorkflowEngine(
                repo_root=repo,
                config=cfg,
                spec_store=spec_store,
                store=store,
                sandbox=sandbox,
                runner=runner,
                host=host,
                lesson_provider=injector.select_for_coding,
            )

            spec = spec_store.create_spec(
                kind=SpecKind.FIX,
                slug="trim-greeting-input",
                title="Normalize greeting input whitespace",
                target_branch="feat/stream",
                allowed_paths=["app/"],
            )
            spec_store.mark_ready(spec.id)
            runs = engine.tick()
            if len(runs) != 1 or runs[0].phase != RunPhase.MERGED:
                raise ExplorerExtractionError(
                    f"trace-zero-touch-lifecycle expected 1 MERGED run, got {runs}"
                )

            return _normalize_trace_snapshot(
                trace_id="trace-zero-touch-lifecycle",
                title_zh="单 Spec 零人工介入全自动闭环",
                subtitle_zh=(
                    "ready -> coding (LES-001) -> path_check -> pr_sync -> "
                    "review (零经验) -> verify -> merged"
                ),
                scenario_summary_zh=(
                    "非受保护特性分支上的 FIX 契约全自动闭环：激活态经验 LES-001 仅注入编码阶段，"
                    "独立审查阶段 lessons_injected 严格为空，验证通过后自动合入并归档至 archive/。"
                ),
                tmp_root=tmp_root,
                repo_dir=repo,
                store=store,
                spec_store=spec_store,
                expected_spec_order=["FIX-001"],
            )


class _DynamicPocMockRunner(MockRunner):
    """MockRunner subclass resolving dynamic run_id finding IDs for Skeptic & PoC rounds."""

    def run_review(self, request: ReviewRequest) -> ReviewResult:
        if request.review_mode == ReviewMode.SKEPTIC_VERIFY and request.prior_findings:
            verdicts: list[FindingVerificationVerdict] = []
            for item in request.prior_findings:
                is_false_positive = "false positive" in item.title.lower()
                verdicts.append(
                    FindingVerificationVerdict(
                        finding_id=item.id,
                        confirmed=not is_false_positive,
                        rationale=(
                            "Refuted by independent Skeptic Verifier: branch is unreachable."
                            if is_false_positive
                            else "Confirmed by Skeptic Verifier: add() uses subtraction operator."
                        ),
                    )
                )
            return ReviewResult(
                summary=f"Skeptic verifier evaluated {len(verdicts)} finding(s).",
                findings=[],
                verdicts=verdicts,
                output_log=(
                    "Dynamic Skeptic Verifier refuted 1 false positive and confirmed 1 defect."
                ),
                duration_ms=20,
            )

        if request.review_mode == ReviewMode.POC_GENERATION and request.prior_findings:
            target = request.prior_findings[0]
            proposal = PocProposal(
                finding_id=target.id,
                repro_possible=True,
                rel_test_path="tests/test_poc_calc.py",
                test_code=(
                    "from app.calc import add\n\n\n"
                    "def test_add_repro() -> None:\n"
                    "    assert add(2, 3) == 5\n"
                ),
                rationale="Minimal pytest reproducer demonstrating subtraction bug in add().",
            )
            return ReviewResult(
                summary="PoC generator proposed 1 isolated reproducer test.",
                findings=[],
                poc_proposals=[proposal],
                output_log="Generated minimal pytest reproducer tests/test_poc_calc.py.",
                duration_ms=22,
            )

        return super().run_review(request)


def _record_trace_review_convergence_poc() -> dict[str, Any]:
    """Trace 2: Round 0 Skeptic + ephemeral PoC confirmation -> Round 1 Auto-Fix merge."""
    with tempfile.TemporaryDirectory(prefix="fc-explorer-trace2-") as tmp:
        tmp_root = Path(tmp)
        repo = _init_trace_repo(tmp_root / "repo", branches=["feat/converge"])
        state_dir = tmp_root / "state"
        cfg = ProjectConfig(
            project_name="explorer-demo",
            default_branch="main",
            default_verify_cmd='python3 -c "from app.calc import add; assert add(2, 3) == 5"',
            review_policy=ReviewPolicyConfig(
                skeptic_verifier_mode="blocking_only",
                poc_gate_mode=PocGateMode.BLOCKING_ONLY,
                poc_categories=["correctness", "boundary", "security"],
            ),
        )
        save_config(repo, cfg)
        spec_store = FilesystemSpecStore(specs_root_path(repo, cfg), repo_root=repo)
        spec_store.ensure_dirs()

        lesson_store = FilesystemLessonStore(specs_root_path(repo, cfg) / "lessons")
        lesson_store.save_lesson(
            Lesson(
                id="LES-001",
                title="Verify arithmetic operators with boundary assertions",
                status=LessonStatus.ACTIVE,
                applies_to_kinds=[SpecKind.FIX],
                path_globs=["app/**"],
                cue="Editing arithmetic or calculation helpers under app/",
                guidance=(
                    "Double-check binary operators and verify sample inputs before handing off."
                ),
            )
        )
        injector = LessonInjector(lesson_store)

        runner = _DynamicPocMockRunner(
            {
                "FIX-001": MockScenario(
                    initial_files={
                        "app/calc.py": ("def add(a: int, b: int) -> int:\n    return a - b\n")
                    },
                    autofix_files_by_round={
                        1: {"app/calc.py": ("def add(a: int, b: int) -> int:\n    return a + b\n")}
                    },
                    findings_by_round={
                        0: [
                            MockFindingSpec(
                                severity=FindingSeverity.MAJOR,
                                category="correctness",
                                file_path="app/calc.py",
                                line=1,
                                title="False positive null-check warning",
                                detail=(
                                    "Claimed integer arguments might be None despite annotations."
                                ),
                            ),
                            MockFindingSpec(
                                severity=FindingSeverity.BLOCKER,
                                category="correctness",
                                file_path="app/calc.py",
                                line=2,
                                title="Incorrect subtraction operator in add()",
                                detail="Function add() returns a - b instead of a + b.",
                            ),
                        ],
                        1: [],
                    },
                    coding_duration_ms=42,
                    review_duration_ms=28,
                )
            }
        )

        with RuntimeStore(runtime_db_path(repo)) as store:
            sandbox = GitWorktreeSandbox(
                repo,
                protected_paths=cfg.protected_paths,
                state_dir=state_dir,
                prepend_worktree_pythonpath=True,
            )
            host = LocalGitAdapter(repo, store)
            engine = WorkflowEngine(
                repo_root=repo,
                config=cfg,
                spec_store=spec_store,
                store=store,
                sandbox=sandbox,
                runner=runner,
                host=host,
                lesson_provider=injector.select_for_coding,
            )

            spec = spec_store.create_spec(
                kind=SpecKind.FIX,
                slug="fix-calc-operator",
                title="Implement add() arithmetic helper with PoC review gate",
                target_branch="feat/converge",
                allowed_paths=["app/"],
            )
            spec_store.mark_ready(spec.id)
            runs = engine.tick()
            if len(runs) != 1 or runs[0].phase != RunPhase.MERGED or runs[0].autofix_round != 1:
                raise ExplorerExtractionError(
                    f"trace-review-convergence-poc expected 1 MERGED run after round 1, got {runs}"
                )

            snapshot = _normalize_trace_snapshot(
                trace_id="trace-review-convergence-poc",
                title_zh="三层收敛审查 + 临时沙箱 PoC 门控与自动修复闭环",
                subtitle_zh=(
                    "Round 0 Skeptic 反驳误报 + PoC 实锤阻塞缺陷 -> "
                    "Round 1 Auto-Fix (LES-001) 收敛合入"
                ),
                scenario_summary_zh=(
                    "Round 0 编码与 Round 1 Auto-Fix 注入激活经验 [LES-001]，而独立审查保持零经验"
                    "隔离（lessons_injected: []）：Round 0 独立审查报告 2 条阻塞级发现，Skeptic "
                    "Verifier 过滤 1 条误报，剩余 1 条真实缺陷在临时隔离工作树中通过 pytest PoC "
                    "复现确认并附带失败摘录，驱动 Round 1 Auto-Fix 精准修复后通过二轮审查并合入。"
                ),
                tmp_root=tmp_root,
                repo_dir=repo,
                store=store,
                spec_store=spec_store,
                expected_spec_order=["FIX-001"],
            )
            coding_or_autofix = [
                s for s in snapshot["timeline_steps"] if s["kind"] in ("coding", "autofix")
            ]
            if not any(s["lessons_injected"] == ["LES-001"] for s in coding_or_autofix):
                raise ExplorerExtractionError(
                    "trace-review-convergence-poc expected LES-001 injected into coding/autofix"
                )
            if any(
                s["lessons_injected"] for s in snapshot["timeline_steps"] if s["kind"] == "review"
            ):
                raise ExplorerExtractionError(
                    "trace-review-convergence-poc violated epistemic isolation on review step"
                )
            return snapshot


def _record_trace_concurrent_merge_queue() -> dict[str, Any]:
    """Trace 3: 3 concurrent Specs with `path_overlap_policy: defer` and serialized Merge Queue."""
    with tempfile.TemporaryDirectory(prefix="fc-explorer-trace3-") as tmp:
        tmp_root = Path(tmp)
        repo = _init_trace_repo(tmp_root / "repo", branches=["feat/concurrent"])
        cfg = ProjectConfig(
            project_name="explorer-demo",
            default_branch="main",
            max_concurrent_runs=2,
            path_overlap_policy=PathOverlapPolicy.DEFER,
            merge_freshness_policy=MergeFreshnessPolicy.TRIAL_MERGE_VERIFY,
            default_verify_cmd=(
                'python3 -c "from app.service import greet; '
                "assert greet('world') == 'hello world'\""
            ),
        )
        save_config(repo, cfg)
        spec_store = FilesystemSpecStore(specs_root_path(repo, cfg), repo_root=repo)
        spec_store.ensure_dirs()

        disjoint_started = threading.Event()
        disjoint_finished = threading.Event()

        class _CoordinatedConcurrentRunner(MockRunner):
            def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
                if request.spec.id == "FIX-003":
                    disjoint_started.set()
                elif request.spec.id == "FIX-001":
                    # Hold briefly so FIX-001 and FIX-003 genuinely run in parallel while
                    # FIX-002 is deferred by `path_overlap_policy: defer`, and finish in order.
                    disjoint_started.wait(timeout=3.0)
                    disjoint_finished.wait(timeout=3.0)
                return super().run_coding(request, lessons)

        runner = _CoordinatedConcurrentRunner(
            {
                "FIX-001": MockScenario(
                    initial_files={"app/shared.py": "STEP_ONE = True\n"},
                    coding_duration_ms=55,
                    review_duration_ms=25,
                ),
                "FIX-002": MockScenario(
                    initial_files={
                        "app/shared.py": "STEP_ONE = True\nSTEP_TWO = True\n",
                    },
                    coding_duration_ms=40,
                    review_duration_ms=20,
                ),
                "FIX-003": MockScenario(
                    initial_files={"app/independent.py": "DISJOINT = True\n"},
                    coding_duration_ms=35,
                    review_duration_ms=20,
                ),
            }
        )

        with RuntimeStore(runtime_db_path(repo)) as store:
            sandbox = GitWorktreeSandbox(
                repo,
                protected_paths=cfg.protected_paths,
                prepend_worktree_pythonpath=True,
            )
            host = LocalGitAdapter(repo, store)
            engine = WorkflowEngine(
                repo_root=repo,
                config=cfg,
                spec_store=spec_store,
                store=store,
                sandbox=sandbox,
                runner=runner,
                host=host,
            )

            s1 = spec_store.create_spec(
                kind=SpecKind.FIX,
                slug="shared-path-first",
                title="Update shared module part A",
                target_branch="feat/concurrent",
                allowed_paths=["app/shared.py"],
            )
            s2 = spec_store.create_spec(
                kind=SpecKind.FIX,
                slug="shared-path-deferred",
                title="Update shared module part B (deferred on overlap)",
                target_branch="feat/concurrent",
                allowed_paths=["app/shared.py"],
            )
            s3 = spec_store.create_spec(
                kind=SpecKind.FIX,
                slug="disjoint-parallel",
                title="Add independent helper module in parallel",
                target_branch="feat/concurrent",
                allowed_paths=["app/independent.py"],
            )
            for item in (s1, s2, s3):
                spec_store.mark_ready(item.id)

            def _on_complete(run: Any) -> None:
                if getattr(run, "spec_id", None) == "FIX-003":
                    disjoint_finished.set()

            scheduler = ConcurrentScheduler(
                engine,
                interval=5.0,
                on_run_complete=_on_complete,
            )
            summary = scheduler.run_forever(drain=True)
            if summary.executed_runs != 3:
                raise ExplorerExtractionError(
                    f"trace-concurrent-merge-queue expected 3 executed runs, got {summary}"
                )

            return _normalize_trace_snapshot(
                trace_id="trace-concurrent-merge-queue",
                title_zh="并发调度、路径重叠避让与按分支串行 Merge Queue",
                subtitle_zh=(
                    "3 个 Spec：FIX-001 与 FIX-003 并行执行，"
                    "FIX-002 触发 path_overlap 延迟避让后即时补位合入"
                ),
                scenario_summary_zh=(
                    "在 `max_concurrent_runs=2` 与 `path_overlap_policy: defer` 下，"
                    "ConcurrentScheduler 同时派发路径不相交的 FIX-001 与 FIX-003，"
                    "将与 FIX-001 路径重叠的 FIX-002 记为 `scheduler.deferred`；"
                    "按目标分支串行化的 Merge Queue 先后合入 FIX-003 与 FIX-001 后"
                    "立即唤醒补位 FIX-002。"
                ),
                tmp_root=tmp_root,
                repo_dir=repo,
                store=store,
                spec_store=spec_store,
                expected_spec_order=["FIX-003", "FIX-001", "FIX-002"],
                parallel_waves=[["FIX-001", "FIX-003"], ["FIX-002"]],
            )


def _record_trace_human_gates() -> dict[str, Any]:
    """Trace 4: Real control-plane trajectories triggering all four `Needs You` gates."""
    with tempfile.TemporaryDirectory(prefix="fc-explorer-trace4-") as tmp:
        tmp_root = Path(tmp)
        repo = _init_trace_repo(tmp_root / "repo", branches=["feat/gates"])
        cfg = ProjectConfig(
            project_name="explorer-demo",
            default_branch="main",
            max_concurrent_runs=1,
            max_autofix_rounds=2,
            default_verify_cmd=(
                'python3 -c "from app.service import greet; '
                "assert greet('world') == 'hello world'\""
            ),
        )
        save_config(repo, cfg)
        spec_store = FilesystemSpecStore(specs_root_path(repo, cfg), repo_root=repo)
        spec_store.ensure_dirs()

        bug_a = MockFindingSpec(
            severity=FindingSeverity.MAJOR,
            title="Missing mutex around shared cache",
            detail="Concurrent access requires lock protection.",
            file_path="app/fc_fix_002.py",
            line=1,
        )
        bug_b = MockFindingSpec(
            severity=FindingSeverity.MAJOR,
            title="Unbounded retry loop",
            detail="Add explicit retry cap.",
            file_path="app/fc_fix_002.py",
            line=2,
        )
        bug_c = MockFindingSpec(
            severity=FindingSeverity.MAJOR,
            title="Unclosed resource descriptor",
            detail="Use context manager.",
            file_path="app/fc_fix_002.py",
            line=3,
        )

        runner = MockRunner(
            {
                "FIX-001": MockScenario(
                    initial_files={
                        "app/service.py": 'def greet(name: str) -> str:\n    return f"hi {name}"\n',
                        "tests/test_service.py": "def test_greet() -> None:\n    assert True\n",
                    },
                    coding_duration_ms=35,
                ),
                "FIX-002": MockScenario(
                    findings_by_round={
                        0: [bug_a, bug_b, bug_c],
                        1: [bug_a, bug_b],
                        2: [bug_a],
                    },
                    coding_duration_ms=30,
                    review_duration_ms=20,
                ),
                "FIX-003": MockScenario(
                    initial_files={"app/release_note.py": "RELEASE_READY = True\n"},
                    coding_duration_ms=35,
                    review_duration_ms=20,
                ),
            }
        )

        with RuntimeStore(runtime_db_path(repo)) as store:
            sandbox = GitWorktreeSandbox(
                repo,
                protected_paths=cfg.protected_paths,
                prepend_worktree_pythonpath=True,
            )
            host = LocalGitAdapter(repo, store)
            engine = WorkflowEngine(
                repo_root=repo,
                config=cfg,
                spec_store=spec_store,
                store=store,
                sandbox=sandbox,
                runner=runner,
                host=host,
            )

            # Gate 1: spec_review_required (FEAT default spec_review: true)
            s_review = spec_store.create_spec(
                kind=SpecKind.FEAT,
                slug="new-api-contract",
                title="Gate 1: Upfront spec review required",
                target_branch="feat/gates",
                allowed_paths=["app/"],
            )
            spec_store.mark_ready(s_review.id)

            # Gate 2: path_boundary_violation (touches protected tests/test_service.py)
            s_path = spec_store.create_spec(
                kind=SpecKind.FIX,
                slug="unauthorized-test-edit",
                title="Gate 2: Unauthorized protected path edit",
                target_branch="feat/gates",
                allowed_paths=["app/"],
            )
            spec_store.mark_ready(s_path.id)

            # Gate 3: circuit_breaker_tripped (exceeds max_autofix_rounds=2)
            s_breaker = spec_store.create_spec(
                kind=SpecKind.FIX,
                slug="exhausted-autofix",
                title="Gate 3: Autofix budget exhausted",
                target_branch="feat/gates",
                allowed_paths=["app/"],
            )
            spec_store.mark_ready(s_breaker.id)

            # Gate 4: awaiting_pr_approval (clean run targeting protected `main`)
            s_pr = spec_store.create_spec(
                kind=SpecKind.FIX,
                slug="protected-main-delivery",
                title="Gate 4: Protected branch awaiting PR approval",
                target_branch="main",
                allowed_paths=["app/"],
            )
            spec_store.mark_ready(s_pr.id)

            # Execute deterministically one Spec per tick until all 3 runnable Specs hit their gates
            for _ in range(3):
                engine.tick()
            engine.sync_specs()

            views = {sv.id: sv for sv in store.build_spec_views(spec_store.list_specs())}
            expected_gates = {
                "FEAT-001": NeedsHumanGate.SPEC_REVIEW_REQUIRED,
                "FIX-001": NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                "FIX-002": NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                "FIX-003": NeedsHumanGate.AWAITING_PR_APPROVAL,
            }
            for sid, gate in expected_gates.items():
                actual_gate = views[sid].active_gate
                if actual_gate != gate:
                    raise ExplorerExtractionError(
                        f"trace-human-gates: Spec {sid} expected gate {gate.value}, "
                        f"got {actual_gate}"
                    )

            return _normalize_trace_snapshot(
                trace_id="trace-human-gates",
                title_zh="四道高杠杆人工门控（Needs You）实录轨迹",
                subtitle_zh=(
                    "spec_review_required / path_boundary_violation / "
                    "circuit_breaker_tripped / awaiting_pr_approval"
                ),
                scenario_summary_zh=(
                    "在同一隔离控制面内依次触发 ForgeCruise 全部四类高杠杆人工介入节点，"
                    "完整呈现越界建 PR 前拦截、有界自动修复熔断、"
                    "受保护主干 PR 审批门控及精确恢复 CLI。"
                ),
                tmp_root=tmp_root,
                repo_dir=repo,
                store=store,
                spec_store=spec_store,
                expected_spec_order=["FIX-001", "FIX-002", "FIX-003"],
            )


def record_golden_traces() -> list[dict[str, Any]]:
    """Run and normalize all 4 deterministic Golden Traces using real control-plane components."""
    return [
        _record_trace_zero_touch(),
        _record_trace_review_convergence_poc(),
        _record_trace_concurrent_merge_queue(),
        _record_trace_human_gates(),
    ]


# ----------------------------------------------------------------------
# Deterministic `docs/zh/codebase-map.md` Projection Renderer
# ----------------------------------------------------------------------


def _top_symbols_label(symbols: list[dict[str, Any]], *, limit: int = 5) -> str:
    top_level = [
        sym["name"]
        for sym in symbols
        if sym.get("kind") in {"class", "protocol", "function", "async_function", "component"}
        and not str(sym.get("name", "")).startswith("_")
    ]
    if not top_level:
        top_level = [sym["name"] for sym in symbols[:limit]]
    selected = top_level[:limit]
    return ", ".join(f"`{name}`" for name in selected) if selected else "—"


def render_codebase_map_markdown(extracted: dict[str, Any]) -> str:
    """Render a deterministic Chinese `docs/zh/codebase-map.md` from extracted explorer data."""
    stats = extracted["stats"]
    domains: list[dict[str, Any]] = extracted["domains"]
    modules: list[dict[str, Any]] = extracted["modules"]
    api_routes: list[dict[str, Any]] = extracted["api_routes"]
    cli_commands: list[dict[str, Any]] = extracted["cli_commands"]

    modules_by_domain: dict[str, list[dict[str, Any]]] = {dom["id"]: [] for dom in domains}
    for mod in modules:
        modules_by_domain.setdefault(mod["domain"], []).append(mod)

    lines: list[str] = [
        (
            "<!-- Generated by docs-app/scripts/extract_explorer_data.py "
            "--sync-codebase-map; do not edit manually. -->"
        ),
        "# 架构与源码地图：五大领域模块职责、状态机与接口索引",
        "",
        (
            "ForgeCruise 采用顶层扁平化包结构：Python 控制面内核位于 "
            "[`forgecruise/`](../../forgecruise/)，只读工程控制台位于 "
            "[`web/`](../../web/)。本文档由 "
            "[`docs/zh/modules.yaml`](modules.yaml) 与 live AST 提取管线确定性生成，"
            f"共索引 **{stats['python_modules']}** 个 Python 核心模块与 "
            f"**{stats['web_modules']}** 个前端核心模块（合计 **{stats['total_loc']}** 行代码）。"
        ),
        "",
        "---",
        "",
        "## 一、五大架构领域与模块职责索引",
        "",
    ]

    for dom in domains:
        dom_modules = sorted(modules_by_domain.get(dom["id"], []), key=lambda m: str(m["path"]))
        lines.extend(
            [
                f"### {dom['order']}. {dom['name_zh']}（`{dom['id']}`）",
                "",
                dom["description_zh"],
                "",
                "| 模块路径 | LOC | 核心符号 | 职责与关键不变量 |",
                "| --- | ---: | --- | --- |",
            ]
        )
        for mod in dom_modules:
            rel_link = f"../../{mod['path']}"
            symbols_cell = _top_symbols_label(mod["symbols"])
            invariants = "；".join(mod["invariants_zh"])
            desc = f"{mod['summary_zh']} 关键不变量：{invariants}"
            desc_escaped = desc.replace("|", "\\|")
            row = (
                f"| [`{mod['path']}`]({rel_link}) | {mod['loc']} "
                f"| {symbols_cell} | {desc_escaped} |"
            )
            lines.append(row)
        lines.append("")

    lines.extend(
        [
            "---",
            "",
            "## 二、核心自主闭环状态机与四道人工门控",
            "",
            "```mermaid",
            "flowchart TD",
            (
                '    Start["WorkflowEngine.tick() / ConcurrentScheduler"] --> '
                'Recover["reconcile_interrupted_runs() 启动对账"]'
            ),
            '    Recover --> Claim["按 depends_on + path_overlap_policy 认领 ready Spec"]',
            '    Claim --> Prepare["GitWorktreeSandbox.prepare_worktree() (禁用 Hooks)"]',
            '    Prepare --> Inject["LessonInjector.select_for_coding() (仅注入 active 经验)"]',
            '    Inject --> Code["AgentRunner.run_coding(request, active_lessons)"]',
            '    Code --> Guard["evaluate_path_boundaries() + Spec 防篡改校验"]',
            '    Guard -->|"越界"| GatePath["Needs You: path_boundary_violation"]',
            '    Guard -->|"通过"| SyncPR["commit_all() + host.ensure_pull_request()"]',
            (
                '    SyncPR --> Review["ReviewOrchestrator 三层收敛审查 '
                '(零经验注入 + 只读断言 + PoC 门控)"]'
            ),
            (
                '    Review -->|"确认阻塞且未超限"| '
                'AutoFix["run_coding(is_autofix=True, active_lessons)"]'
            ),
            "    AutoFix --> Guard",
            '    Review -->|"超限或冲突"| GateBreaker["Needs You: circuit_breaker_tripped"]',
            '    Review -->|"0 Blocker & 0 Major"| Verify["run_verify(白名单环境清洗) + 检查 CI"]',
            '    Verify -->|"失败且未超限"| AutoFix',
            '    Verify -->|"失败且超限"| GateBreaker',
            '    Verify -->|"通过"| BranchGate{"目标分支受保护且未审批?"}',
            '    BranchGate -->|"是"| GatePR["Needs You: awaiting_pr_approval"]',
            (
                '    BranchGate -->|"否"| '
                'Merge["GitRepoLocks.merge_branch() -> '
                'host.merge_pull_request() + archive_spec()"]'
            ),
            "```",
            "",
            "---",
            "",
            "## 三、只读 `/api/*` 观测接口清单",
            "",
            "| 方法 | 路径 | 响应模型 | 处理器符号 | 职责说明 |",
            "| --- | --- | --- | --- | --- |",
        ]
    )

    for route in api_routes:
        summary_escaped = str(route["summary"]).replace("|", "\\|")
        resp_escaped = str(route["response_model"]).replace("|", "\\|")
        lines.append(
            f"| `{route['method']}` | `{route['path']}` | `{resp_escaped}` | "
            f"`{route['handler_symbol']}` | {summary_escaped} |"
        )

    lines.extend(
        [
            "",
            "---",
            "",
            "## 四、CLI 写入口命令组概览",
            "",
            "| 命令组 | 子命令列表 |",
            "| --- | --- |",
        ]
    )

    by_group: dict[str, list[str]] = {}
    for cmd in cli_commands:
        by_group.setdefault(str(cmd["group"]), []).append(f"`{cmd['command']}`")
    for group_name in sorted(by_group.keys()):
        joined = "、".join(by_group[group_name])
        lines.append(f"| `{group_name}` | {joined} |")

    lines.extend(
        [
            "",
            "延伸阅读：[工程师手册总览](README.md) · [实战工作流手册](workflow-guide.md) · "
            "[Harness 自演进详解](harness-evolution.md)",
            "",
        ]
    )
    return "\n".join(lines)


# ----------------------------------------------------------------------
# Top-Level Orchestration & CLI Entrypoint
# ----------------------------------------------------------------------


POLICY_LAB_ANCHOR_SPECS: dict[str, dict[str, tuple[str, str, str]]] = {
    "gates": {
        "impl": (
            "forgecruise/workspace.py",
            "evaluate_path_boundaries",
            "路径边界与受保护目录确定性校验",
        ),
        "test": (
            "tests/unit/test_path_guards.py",
            "test_evaluate_path_boundaries_preserves_leading_dot_paths",
            "点目录路径边界保留单元测试",
        ),
    },
    "poc": {
        "impl": (
            "forgecruise/review.py",
            "classify_poc_execution",
            "临时沙箱 PoC 退出码与输出分类裁决",
        ),
        "test": (
            "tests/unit/test_poc_verification_gate.py",
            "test_classify_poc_execution_covers_refuted_confirmed_and_inconclusive",
            "PoC 退出码与异常输出分类单元测试",
        ),
    },
    "epistemic": {
        "impl": (
            "forgecruise/harness/lessons.py",
            "LessonInjector.select_for_coding",
            "编码侧激活经验筛选（独立审查恒零注入）",
        ),
        "test": (
            "tests/unit/test_harness_and_lessons.py",
            "test_lesson_injector_filters_active_and_preserves_reviewer_isolation",
            "经验筛选与审查零注入认识论隔离测试",
        ),
    },
    "concurrency": {
        "impl": (
            "forgecruise/workspace.py",
            "paths_may_overlap",
            "Spec allowed_paths 路径重叠判定",
        ),
        "test": (
            "tests/unit/test_concurrency_primitives.py",
            "test_paths_may_overlap_matrix",
            "路径重叠判定矩阵测试",
        ),
    },
}


def extract_policy_lab_anchors(
    symbol_index_by_file: dict[str, dict[str, dict[str, Any]]],
    repo_root: Path,
) -> dict[str, dict[str, dict[str, Any]]]:
    """AST-resolve verbatim source & test anchors for Policy Lab (eliminates handwritten code)."""
    resolved: dict[str, dict[str, dict[str, Any]]] = {}
    for policy_id, entries in sorted(POLICY_LAB_ANCHOR_SPECS.items()):
        resolved[policy_id] = {}
        for role, (rel_file, symbol_name, label) in entries.items():
            anchor = resolve_code_anchor(
                CodeAnchor(file=rel_file, symbol=symbol_name, label=label, context_lines=2),
                symbol_index_by_file=symbol_index_by_file,
                repo_root=repo_root,
                context_label=f"policy_anchors.{policy_id}.{role}",
            )
            resolved[policy_id][role] = anchor.model_dump()
    return resolved


def extract_explorer_payload(
    *,
    repo_root: Path = REPO_ROOT,
    tours_dir: Path | None = None,
    require_tours: bool = False,
    skip_traces: bool = False,
) -> dict[str, Any]:
    """Run the full deterministic ForgeCruise explorer extraction pipeline."""
    taxonomy = load_module_taxonomy(repo_root)
    domains, modules, edges, symbol_index_by_file = extract_codebase_ast(taxonomy, repo_root)
    models = extract_models_catalog(symbol_index_by_file)
    configs = extract_configs_catalog(symbol_index_by_file)
    cli_commands = extract_cli_commands(repo_root)
    api_routes = extract_api_routes(repo_root)
    policy_anchors = extract_policy_lab_anchors(symbol_index_by_file, repo_root)

    overview_path = repo_root / OVERVIEW_MD_REL
    if not overview_path.is_file():
        raise ExplorerExtractionError(f"Missing overview document: {OVERVIEW_MD_REL.as_posix()}")
    overview_markdown = overview_path.read_text(encoding="utf-8")

    resolved_tours_dir = tours_dir if tours_dir is not None else (repo_root / TOURS_DIR_REL)
    tours = load_and_verify_tours(
        resolved_tours_dir,
        symbol_index_by_file=symbol_index_by_file,
        repo_root=repo_root,
        require_tours=require_tours,
    )

    traces = [] if skip_traces else record_golden_traces()

    python_modules = [m for m in modules if m["language"] == "python"]
    web_modules = [m for m in modules if m["language"] != "python"]
    stats = {
        "python_modules": len(python_modules),
        "web_modules": len(web_modules),
        "total_modules": len(modules),
        "python_loc": sum(int(m["loc"]) for m in python_modules),
        "web_loc": sum(int(m["loc"]) for m in web_modules),
        "total_loc": sum(int(m["loc"]) for m in modules),
        "total_symbols": sum(len(m["symbols"]) for m in modules),
        "total_edges": len(edges),
        "total_models": sum(1 for item in models if item["kind"] == "model"),
        "total_enums": sum(1 for item in models if item["kind"] == "enum"),
        "total_cli_commands": len(cli_commands),
        "total_api_routes": len(api_routes),
        "total_tours": len(tours),
        "total_traces": len(traces),
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "stats": stats,
        "domains": domains,
        "modules": modules,
        "edges": edges,
        "models": models,
        "configs": configs,
        "cli_commands": cli_commands,
        "api_routes": api_routes,
        "policy_anchors": policy_anchors,
        "overview_markdown": overview_markdown,
        "tours": tours,
        "traces": traces,
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for extracting explorer JSON and syncing/checking `codebase-map.md`."""
    parser = argparse.ArgumentParser(
        description="Extract deterministic ForgeCruise architecture explorer data."
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Destination path for deterministic sorted-key JSON output.",
    )
    parser.add_argument(
        "--require-tours",
        action="store_true",
        help="Fail if docs/zh/tours/ contains zero tour Markdown files.",
    )
    parser.add_argument(
        "--skip-traces",
        action="store_true",
        help="Skip recording the 4 real MockRunner Golden Traces (fast unit-test mode).",
    )
    parser.add_argument(
        "--sync-codebase-map",
        action="store_true",
        help="Write rendered Markdown module map to docs/zh/codebase-map.md.",
    )
    parser.add_argument(
        "--check-codebase-map",
        action="store_true",
        help="Exit non-zero if docs/zh/codebase-map.md differs from rendered output.",
    )
    args = parser.parse_args(argv)

    payload = extract_explorer_payload(
        repo_root=REPO_ROOT,
        require_tours=args.require_tours,
        skip_traces=args.skip_traces,
    )

    if args.sync_codebase_map and args.check_codebase_map:
        parser.error("--sync-codebase-map and --check-codebase-map are mutually exclusive.")

    codebase_map_path = REPO_ROOT / CODEBASE_MAP_REL
    if args.sync_codebase_map:
        rendered_md = render_codebase_map_markdown(payload)
        codebase_map_path.write_text(rendered_md, encoding="utf-8")
    elif args.check_codebase_map:
        rendered_md = render_codebase_map_markdown(payload)
        current_md = (
            codebase_map_path.read_text(encoding="utf-8") if codebase_map_path.is_file() else ""
        )
        if current_md != rendered_md:
            sys.stderr.write(
                f"{CODEBASE_MAP_REL.as_posix()} is out of sync with extracted metadata. "
                "Run `python3 docs-app/scripts/extract_explorer_data.py --sync-codebase-map`.\n"
            )
            return 1

    rendered_json = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered_json, encoding="utf-8")
    elif not args.sync_codebase_map and not args.check_codebase_map:
        sys.stdout.write(rendered_json)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
