"""Deterministic AST/static architecture snapshot builder for Python and TypeScript repos."""

from __future__ import annotations

import ast
import posixpath
import re
import subprocess
import threading
from collections import defaultdict
from pathlib import Path

from forgecruise.models import (
    ArchitectureEdge,
    ArchitectureLayerSummary,
    ArchitectureModuleNode,
    ArchitectureSnapshot,
    utc_now_iso,
)
from forgecruise.workspace import build_sanitized_env

_PARSE_CACHE_LOCK = threading.Lock()
_PARSE_CACHE_MAX = 4096
_PARSE_CACHE: dict[
    tuple[str, int, int],
    tuple[int, str, int, int, list[str], list[str]],
] = {}

_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "dist",
        "build",
        "__pycache__",
        ".forgecruise",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        "htmlcov",
        "coverage",
        ".next",
        ".turbo",
        "tests",
        "test",
        "__tests__",
        "specs",
        "docs",
    }
)

_TS_EXTENSIONS: frozenset[str] = frozenset({".ts", ".tsx", ".js", ".jsx"})

# Declarative L0 -> L4 ForgeCruise layers matching tests/hygiene/test_architecture_guard.py
FORGECRUISE_LAYER_RANK: dict[str, int] = {
    "models": 0,
    "ports": 0,
    "config": 1,
    "specs": 1,
    "store": 1,
    "workspace": 1,
    "handoff": 1,
    "harness": 1,
    "hosts": 2,
    "runners": 2,
    "ade": 2,
    "review": 2,
    "engine": 3,
    "repos": 3,
    "scheduler": 3,
    "workspace_daemon": 3,
    "api": 4,
    "cli": 4,
}

_FORGECRUISE_LAYER_META: dict[int, tuple[str, str]] = {
    0: ("L0_foundation", "L0 Foundation"),
    1: ("L1_domain", "L1 Domain & State"),
    2: ("L2_adapters", "L2 Adapters & Review"),
    3: ("L3_orchestration", "L3 Orchestration"),
    4: ("L4_interface", "L4 Interface (API / CLI)"),
}

_HOST_ADAPTERS: frozenset[str] = frozenset({"github", "gitlab", "bitbucket", "local"})
_HOST_SHARED: frozenset[str] = frozenset({"common"})
_RUNNER_ADAPTERS: frozenset[str] = frozenset({"codex", "antigravity", "mock"})
_RUNNER_SHARED: frozenset[str] = frozenset({"base", "prompts", "parsing"})

_TS_IMPORT_RE = re.compile(
    r"""^\s*(?:import|export)\b[^;\n]*(?:\n[^;\n]*){0,12}\bfrom\s+["'](\.[^"']+)["']"""
    r"""|^\s*import\s+["'](\.[^"']+)["']""",
    re.MULTILINE,
)
_TS_EXPORT_DECL_RE = re.compile(
    r"""^\s*export\s+(?:default\s+)?(?:declare\s+)?(?:async\s+)?"""
    r"""(function|class|interface|type|const|enum)\s+([A-Za-z_$][A-Za-z0-9_$]*)""",
    re.MULTILINE,
)
_JS_DOC_RE = re.compile(r"^\s*/\*\*([\s\S]*?)\*/")


def _normalize_rel(rel_path: str) -> str:
    cleaned = rel_path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def module_id_for_file(rel_path: str) -> str:
    """Convert a repo-relative source file path into a canonical module identifier."""
    norm = _normalize_rel(rel_path)
    if norm.endswith(".py"):
        no_ext = norm[:-3]
        parts = no_ext.split("/")
        if parts[-1] == "__init__" and len(parts) > 1:
            parts = parts[:-1]
        return ".".join(parts)
    for ext in _TS_EXTENSIONS:
        if norm.endswith(ext):
            no_ext = norm[: -len(ext)]
            if no_ext.endswith("/index"):
                no_ext = no_ext[: -len("/index")]
            return no_ext
    return norm


def classify_architecture_layer(
    rel_path: str,
    *,
    is_forgecruise_repo: bool,
) -> tuple[str, str]:
    """Return `(layer_key, human_label)` for a source file."""
    norm = _normalize_rel(rel_path)
    parts = norm.split("/")
    if is_forgecruise_repo:
        if parts[0] == "forgecruise":
            if len(parts) == 2:
                stem = parts[1].removesuffix(".py")
                if stem == "__init__":
                    return ("L0_foundation", "L0 Foundation")
                rank = FORGECRUISE_LAYER_RANK.get(stem)
            else:
                rank = FORGECRUISE_LAYER_RANK.get(parts[1])
            if rank is not None:
                return _FORGECRUISE_LAYER_META[rank]
            return ("L1_domain", "L1 Domain & State")
        if parts[0] == "web":
            return ("L5_web", "Web Console (React)")

    if len(parts) == 1:
        return ("root", "Root")
    if parts[0] in {"src", "lib", "packages"} and len(parts) >= 3:
        key = f"{parts[0]}/{parts[1]}"
        return (key, key)
    return (parts[0], parts[0])


def check_edge_violation(
    source_mod: str,
    target_mod: str,
    *,
    is_forgecruise_repo: bool,
) -> tuple[bool, str]:
    """Deterministically detect illegal cross-layer or lateral-adapter dependency edges."""
    if not is_forgecruise_repo:
        return False, ""
    if not (source_mod.startswith("forgecruise.") and target_mod.startswith("forgecruise.")):
        return False, ""

    src_parts = source_mod.split(".")
    dst_parts = target_mod.split(".")
    src_pkg = src_parts[1]
    dst_pkg = dst_parts[1]

    if src_pkg == "models" and dst_pkg != "models":
        return True, f"L0 foundation `{source_mod}` must not depend on `{target_mod}`"

    src_rank = FORGECRUISE_LAYER_RANK.get(src_pkg)
    dst_rank = FORGECRUISE_LAYER_RANK.get(dst_pkg)
    if src_rank is not None and dst_rank is not None and dst_rank > src_rank:
        return (
            True,
            f"Upward layer dependency L{src_rank} (`{src_pkg}`) -> L{dst_rank} (`{dst_pkg}`)",
        )

    if len(src_parts) >= 3 and len(dst_parts) >= 3:
        src_sub, dst_sub = src_parts[2], dst_parts[2]
        if (
            src_pkg == "hosts"
            and dst_pkg == "hosts"
            and src_sub in _HOST_ADAPTERS
            and dst_sub != src_sub
            and dst_sub not in _HOST_SHARED
        ):
            return True, f"Lateral host adapter coupling `{source_mod}` -> `{target_mod}`"
        if (
            src_pkg == "runners"
            and dst_pkg == "runners"
            and src_sub in _RUNNER_ADAPTERS
            and dst_sub != src_sub
            and dst_sub not in _RUNNER_SHARED
        ):
            return True, f"Lateral runner adapter coupling `{source_mod}` -> `{target_mod}`"

    return False, ""


def _iter_import_statements(stmts: list[ast.stmt]) -> list[ast.Import | ast.ImportFrom]:
    """Walk only statement containers to collect all imports without descending into expressions."""
    found: list[ast.Import | ast.ImportFrom] = []
    stack: list[ast.stmt] = list(stmts)
    while stack:
        stmt = stack.pop()
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            found.append(stmt)
            continue
        body = getattr(stmt, "body", None)
        if body:
            stack.extend(body)
        orelse = getattr(stmt, "orelse", None)
        if orelse:
            stack.extend(orelse)
        finalbody = getattr(stmt, "finalbody", None)
        if finalbody:
            stack.extend(finalbody)
        handlers = getattr(stmt, "handlers", None)
        if handlers:
            for handler in handlers:
                stack.extend(handler.body)
        cases = getattr(stmt, "cases", None)
        if cases:
            for case in cases:
                stack.extend(case.body)
    return found


def extract_python_module_info(
    source: str,
    module_id: str,
    *,
    is_package_init: bool,
) -> tuple[str, int, int, list[str], list[str]]:
    """Parse Python AST returning `(summary, class_count, fn_count, symbols, raw_imports)`."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return ("(syntax error — skipped AST parse)", 0, 0, [], [])

    doc = ast.get_docstring(tree) or ""
    summary = next((line.strip() for line in doc.splitlines() if line.strip()), "")
    if len(summary) > 140:
        summary = f"{summary[:137].rstrip()}..."

    class_count = 0
    fn_count = 0
    symbols: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            class_count += 1
            if not node.name.startswith("_"):
                symbols.append(node.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_count += 1
            if not node.name.startswith("_"):
                symbols.append(node.name)

    pkg_parts = module_id.split(".") if is_package_init else module_id.split(".")[:-1]
    raw_imports: list[str] = []
    for imp_node in _iter_import_statements(tree.body):
        if isinstance(imp_node, ast.Import):
            for alias in imp_node.names:
                raw_imports.append(alias.name)
        else:
            if imp_node.level > 0:
                trim = max(len(pkg_parts) - (imp_node.level - 1), 0)
                base = pkg_parts[:trim]
                target = ".".join([*base, imp_node.module]) if imp_node.module else ".".join(base)
                if target:
                    raw_imports.append(target)
                    for alias in imp_node.names:
                        if alias.name != "*":
                            raw_imports.append(f"{target}.{alias.name}")
            elif imp_node.module:
                raw_imports.append(imp_node.module)
                for alias in imp_node.names:
                    if alias.name != "*":
                        raw_imports.append(f"{imp_node.module}.{alias.name}")

    return (summary, class_count, fn_count, symbols[:24], raw_imports)


def extract_ts_module_info(
    source: str,
    rel_path: str,
) -> tuple[str, int, int, list[str], list[str]]:
    """Deterministically parse TS/JS exports and relative imports using regex."""
    summary = ""
    jsdoc = _JS_DOC_RE.match(source)
    if jsdoc:
        for raw in jsdoc.group(1).splitlines():
            cleaned = raw.strip().lstrip("*").strip()
            if cleaned:
                summary = cleaned[:140]
                break

    class_count = 0
    fn_count = 0
    symbols: list[str] = []
    for kind, name in _TS_EXPORT_DECL_RE.findall(source):
        if kind in {"class", "interface", "enum"}:
            class_count += 1
        else:
            fn_count += 1
        if name not in symbols:
            symbols.append(name)

    parent_dir = posixpath.dirname(_normalize_rel(rel_path))
    raw_imports: list[str] = []
    for spec_from, spec_bare in _TS_IMPORT_RE.findall(source):
        spec = spec_from or spec_bare
        if not spec:
            continue
        joined = posixpath.normpath(posixpath.join(parent_dir, spec))
        raw_imports.append(joined)
        for ext in _TS_EXTENSIONS:
            if joined.endswith(ext):
                raw_imports.append(joined[: -len(ext)])

    return (summary, class_count, fn_count, symbols[:24], raw_imports)


def resolve_import_target(raw_import: str, known_modules: set[str]) -> str | None:
    """Resolve an import path to the longest matching known internal module ID."""
    if raw_import in known_modules:
        return raw_import
    if "." in raw_import:
        parts = raw_import.split(".")
        while len(parts) > 1:
            parts.pop()
            candidate = ".".join(parts)
            if candidate in known_modules:
                return candidate
    if raw_import.endswith("/index"):
        trimmed = raw_import[: -len("/index")]
        if trimmed in known_modules:
            return trimmed
    return None


def _health_for_module(loc: int, *, is_python: bool) -> str:
    if is_python:
        if loc > 950:
            return "hotspot"
        if loc > 600:
            return "watch"
        return "healthy"
    if loc > 850:
        return "hotspot"
    if loc > 500:
        return "watch"
    return "healthy"


def _read_head_sha(repo_root: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "rev-parse", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=build_sanitized_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha or None


def _iter_source_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    if not repo_root.is_dir():
        return files

    def _walk(directory: Path) -> None:
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for entry in entries:
            name = entry.name
            if entry.is_dir():
                if name in _IGNORED_DIRS or name.startswith("."):
                    continue
                _walk(entry)
                continue
            if not entry.is_file():
                continue
            if name.endswith(".py"):
                files.append(entry)
            elif any(name.endswith(ext) for ext in _TS_EXTENSIONS):
                if name.endswith(".d.ts") or ".test." in name or ".spec." in name:
                    continue
                files.append(entry)

    _walk(repo_root)
    return files


def build_architecture_snapshot(
    repo_root: Path,
    *,
    project_id: str | None = None,
) -> ArchitectureSnapshot:
    """Scan a repository deterministically and construct a live `ArchitectureSnapshot`."""
    resolved_root = repo_root.expanduser().resolve()
    head_sha = _read_head_sha(resolved_root)
    if not resolved_root.is_dir():
        return ArchitectureSnapshot(
            generated_at=utc_now_iso(),
            head_sha=head_sha,
            project_id=project_id,
        )

    is_fc_repo = (resolved_root / "forgecruise").is_dir()
    source_files = _iter_source_files(resolved_root)

    parsed_records: list[tuple[str, str, str, str, int, int, int, list[str], list[str], str]] = []
    known_modules: set[str] = set()
    layer_labels: dict[str, str] = {}

    for file_path in source_files:
        rel = _normalize_rel(file_path.relative_to(resolved_root).as_posix())
        mod_id = module_id_for_file(rel)
        known_modules.add(mod_id)
        try:
            st = file_path.stat()
        except OSError:
            continue
        cache_key = (str(file_path), st.st_mtime_ns, st.st_size)
        with _PARSE_CACHE_LOCK:
            cached = _PARSE_CACHE.get(cache_key)

        is_py = rel.endswith(".py")
        if cached is not None:
            loc, summary, cls_cnt, fn_cnt, symbols, raw_imports = cached
        else:
            try:
                text = file_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            loc = len(text.splitlines())
            if is_py:
                summary, cls_cnt, fn_cnt, symbols, raw_imports = extract_python_module_info(
                    text,
                    mod_id,
                    is_package_init=file_path.name == "__init__.py",
                )
            else:
                summary, cls_cnt, fn_cnt, symbols, raw_imports = extract_ts_module_info(text, rel)
            with _PARSE_CACHE_LOCK:
                if len(_PARSE_CACHE) >= _PARSE_CACHE_MAX:
                    _PARSE_CACHE.clear()
                _PARSE_CACHE[cache_key] = (loc, summary, cls_cnt, fn_cnt, symbols, raw_imports)

        layer_key, layer_label = classify_architecture_layer(rel, is_forgecruise_repo=is_fc_repo)
        layer_labels[layer_key] = layer_label
        health = _health_for_module(loc, is_python=is_py)
        parsed_records.append(
            (mod_id, rel, layer_key, summary, loc, cls_cnt, fn_cnt, symbols, raw_imports, health)
        )

    imports_by_mod: dict[str, set[str]] = defaultdict(set)
    imported_by_mod: dict[str, set[str]] = defaultdict(set)
    edges: list[ArchitectureEdge] = []
    seen_edges: set[tuple[str, str]] = set()

    for mod_id, _rel, _layer, _sum, _loc, _cc, _fc, _syms, raw_imports, _health in parsed_records:
        for raw_imp in raw_imports:
            target = resolve_import_target(raw_imp, known_modules)
            if target is None or target == mod_id:
                continue
            if (mod_id, target) in seen_edges:
                continue
            seen_edges.add((mod_id, target))
            imports_by_mod[mod_id].add(target)
            imported_by_mod[target].add(mod_id)
            is_viol, reason = check_edge_violation(
                mod_id,
                target,
                is_forgecruise_repo=is_fc_repo,
            )
            edges.append(
                ArchitectureEdge(
                    source=mod_id,
                    target=target,
                    is_violation=is_viol,
                    violation_reason=reason,
                )
            )

    modules: list[ArchitectureModuleNode] = []
    layer_stats: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    total_loc = 0

    for mod_id, rel, layer_key, summary, loc, cls_cnt, fn_cnt, symbols, _raw, health in sorted(
        parsed_records, key=lambda item: (item[2], item[0])
    ):
        total_loc += loc
        stats = layer_stats[layer_key]
        stats[0] += 1
        stats[1] += loc
        if health == "hotspot":
            stats[2] += 1
        modules.append(
            ArchitectureModuleNode(
                module_id=mod_id,
                file_path=rel,
                layer=layer_key,
                loc=loc,
                class_count=cls_cnt,
                function_count=fn_cnt,
                symbols=symbols,
                imports=sorted(imports_by_mod.get(mod_id, ())),
                imported_by=sorted(imported_by_mod.get(mod_id, ())),
                health=health,  # type: ignore[arg-type]
                summary=summary,
            )
        )

    edges.sort(key=lambda e: (not e.is_violation, e.source, e.target))
    layers = [
        ArchitectureLayerSummary(
            layer=layer_key,
            label=layer_labels.get(layer_key, layer_key),
            module_count=stats[0],
            total_loc=stats[1],
            hotspot_count=stats[2],
        )
        for layer_key, stats in sorted(layer_stats.items(), key=lambda kv: kv[0])
    ]

    return ArchitectureSnapshot(
        generated_at=utc_now_iso(),
        head_sha=head_sha,
        project_id=project_id,
        total_modules=len(modules),
        total_loc=total_loc,
        violation_count=sum(1 for edge in edges if edge.is_violation),
        layers=layers,
        modules=modules,
        edges=edges,
    )
