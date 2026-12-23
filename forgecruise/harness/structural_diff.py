"""Deterministic AST symbol diff, dependency drift detector, and 2-hop blast-radius engine."""

from __future__ import annotations

import ast
import hashlib
import re
import subprocess
from pathlib import Path
from typing import Literal

from forgecruise.harness.architecture import (
    build_architecture_snapshot,
    check_edge_violation,
    extract_python_module_info,
    extract_ts_module_info,
    module_id_for_file,
    resolve_import_target,
)
from forgecruise.models import (
    ArchitectureSnapshot,
    BlastRadiusSummary,
    DependencyEdgeChange,
    StructuralDiff,
    SymbolChange,
)
from forgecruise.workspace import build_sanitized_env

SymbolKind = Literal["class", "function", "method", "export"]
_TS_EXTENSIONS: frozenset[str] = frozenset({".ts", ".tsx", ".js", ".jsx"})

_TS_EXPORT_SIG_RE = re.compile(
    r"""^\s*export\s+(?:default\s+)?(?:declare\s+)?(?:async\s+)?"""
    r"""(function|class|interface|type|const|enum)\s+([A-Za-z_$][A-Za-z0-9_$]*)([^\n{;]*)""",
    re.MULTILINE,
)


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _extract_python_symbol_table(source: str) -> dict[str, tuple[SymbolKind, str, str]]:
    """Return `symbol_name -> (kind, signature_hash, body_hash)` for Python source."""
    if not source.strip():
        return {}
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}

    table: dict[str, tuple[SymbolKind, str, str]] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            is_async = isinstance(node, ast.AsyncFunctionDef)
            ret = ast.dump(node.returns) if node.returns is not None else "None"
            sig = _short_hash(f"fn:{is_async}:{ast.dump(node.args)}:{ret}")
            body = _short_hash(ast.dump(node, include_attributes=False))
            table[node.name] = ("function", sig, body)
        elif isinstance(node, ast.ClassDef):
            bases = ",".join(ast.dump(b) for b in node.bases)
            init_sig = ""
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    m_async = isinstance(item, ast.AsyncFunctionDef)
                    m_ret = ast.dump(item.returns) if item.returns is not None else "None"
                    m_sig = _short_hash(f"m:{m_async}:{ast.dump(item.args)}:{m_ret}")
                    m_body = _short_hash(ast.dump(item, include_attributes=False))
                    table[f"{node.name}.{item.name}"] = ("method", m_sig, m_body)
                    if item.name == "__init__":
                        init_sig = m_sig
            cls_sig = _short_hash(f"cls:{bases}:{init_sig}")
            cls_body = _short_hash(ast.dump(node, include_attributes=False))
            table[node.name] = ("class", cls_sig, cls_body)
    return table


def _extract_ts_symbol_table(source: str) -> dict[str, tuple[SymbolKind, str, str]]:
    """Return `symbol_name -> (kind, signature_hash, body_hash)` for TS/JS exports."""
    if not source.strip():
        return {}
    table: dict[str, tuple[SymbolKind, str, str]] = {}
    lines = source.splitlines()
    for match in _TS_EXPORT_SIG_RE.finditer(source):
        kind_kw, name, sig_tail = match.group(1), match.group(2), match.group(3)
        norm_sig = " ".join(f"{kind_kw} {name} {sig_tail}".split())
        start_line = source[: match.start()].count("\n")
        snippet = "\n".join(lines[start_line : min(start_line + 12, len(lines))])
        table[name] = ("export", _short_hash(norm_sig), _short_hash(snippet))
    return table


def _read_git_blob(repo_root: Path, sha: str, rel_path: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "show", f"{sha}:{rel_path}"],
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
    return proc.stdout


def _read_file_at_ref(
    repo_root: Path,
    sha: str | None,
    rel_path: str,
    *,
    allow_disk_fallback: bool,
) -> str:
    if sha:
        blob = _read_git_blob(repo_root, sha, rel_path)
        if blob is not None:
            return blob
    if allow_disk_fallback:
        disk_path = repo_root / rel_path
        if disk_path.is_file():
            try:
                return disk_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return ""
    return ""


def _resolve_imports_for_source(
    source: str,
    *,
    rel_path: str,
    module_id: str,
    known_modules: set[str],
    is_python: bool,
) -> set[str]:
    if not source.strip():
        return set()
    if is_python:
        _, _, _, _, raw_imports = extract_python_module_info(
            source,
            module_id,
            is_package_init=rel_path.endswith("/__init__.py") or rel_path == "__init__.py",
        )
    else:
        _, _, _, _, raw_imports = extract_ts_module_info(source, rel_path)

    resolved: set[str] = set()
    for raw in raw_imports:
        target = resolve_import_target(raw, known_modules)
        if target is not None and target != module_id:
            resolved.add(target)
        elif is_python and raw.startswith("forgecruise.") and raw != module_id:
            # Preserve unresolved internal forgecruise imports so drift edges are never missed
            parts = raw.split(".")
            resolved.add(".".join(parts[: min(len(parts), 3)]))
    return resolved


def _is_public_symbol(symbol_name: str) -> bool:
    leaf = symbol_name.split(".")[-1]
    return not leaf.startswith("_")


def compute_structural_diff(
    repo_root: Path,
    *,
    base_sha: str | None,
    head_sha: str | None,
    changed_files: list[str],
    snapshot: ArchitectureSnapshot | None = None,
) -> StructuralDiff:
    """Deterministically compute symbol changes, dependency edge changes, and 2-hop blast radius."""
    resolved_root = repo_root.expanduser().resolve()
    arch = snapshot if snapshot is not None else build_architecture_snapshot(resolved_root)
    is_fc_repo = (resolved_root / "forgecruise").is_dir()

    known_modules = {node.module_id for node in arch.modules}
    reverse_graph: dict[str, set[str]] = {
        node.module_id: set(node.imported_by) for node in arch.modules
    }

    symbol_changes: list[SymbolChange] = []
    dependency_changes: list[DependencyEdgeChange] = []
    direct_modules: list[str] = []
    direct_set: set[str] = set()

    for raw_path in sorted({p.strip().replace("\\", "/") for p in changed_files if p.strip()}):
        rel = raw_path[2:] if raw_path.startswith("./") else raw_path
        is_py = rel.endswith(".py")
        is_ts = any(rel.endswith(ext) for ext in _TS_EXTENSIONS) and not rel.endswith(".d.ts")
        if not (is_py or is_ts):
            continue

        mod_id = module_id_for_file(rel)
        known_modules.add(mod_id)
        if mod_id not in direct_set:
            direct_set.add(mod_id)
            direct_modules.append(mod_id)

        before_src = _read_file_at_ref(resolved_root, base_sha, rel, allow_disk_fallback=False)
        after_src = _read_file_at_ref(resolved_root, head_sha, rel, allow_disk_fallback=True)

        before_syms = (
            _extract_python_symbol_table(before_src)
            if is_py
            else _extract_ts_symbol_table(before_src)
        )
        after_syms = (
            _extract_python_symbol_table(after_src)
            if is_py
            else _extract_ts_symbol_table(after_src)
        )

        for name in sorted(set(before_syms) | set(after_syms)):
            b_entry = before_syms.get(name)
            a_entry = after_syms.get(name)
            if b_entry is None and a_entry is not None:
                symbol_changes.append(
                    SymbolChange(
                        file_path=rel,
                        symbol_name=name,
                        symbol_kind=a_entry[0],
                        change_type="added",
                        signature_changed=False,
                    )
                )
            elif b_entry is not None and a_entry is None:
                symbol_changes.append(
                    SymbolChange(
                        file_path=rel,
                        symbol_name=name,
                        symbol_kind=b_entry[0],
                        change_type="removed",
                        signature_changed=True,
                    )
                )
            elif b_entry is not None and a_entry is not None and b_entry[2] != a_entry[2]:
                symbol_changes.append(
                    SymbolChange(
                        file_path=rel,
                        symbol_name=name,
                        symbol_kind=a_entry[0],
                        change_type="modified",
                        signature_changed=(b_entry[1] != a_entry[1]),
                    )
                )

        before_imps = _resolve_imports_for_source(
            before_src,
            rel_path=rel,
            module_id=mod_id,
            known_modules=known_modules,
            is_python=is_py,
        )
        after_imps = _resolve_imports_for_source(
            after_src,
            rel_path=rel,
            module_id=mod_id,
            known_modules=known_modules,
            is_python=is_py,
        )

        for added_target in sorted(after_imps - before_imps):
            is_viol, _reason = check_edge_violation(
                mod_id,
                added_target,
                is_forgecruise_repo=is_fc_repo,
            )
            dependency_changes.append(
                DependencyEdgeChange(
                    source=mod_id,
                    target=added_target,
                    change_type="added",
                    is_architecture_drift=is_viol,
                )
            )
        for removed_target in sorted(before_imps - after_imps):
            dependency_changes.append(
                DependencyEdgeChange(
                    source=mod_id,
                    target=removed_target,
                    change_type="removed",
                    is_architecture_drift=False,
                )
            )

    # 2-hop upstream BFS over reverse dependency graph
    depth_1_set: set[str] = set()
    for mod in direct_modules:
        for upstream in reverse_graph.get(mod, ()):
            if upstream not in direct_set:
                depth_1_set.add(upstream)

    depth_2_set: set[str] = set()
    for hop1 in depth_1_set:
        for upstream in reverse_graph.get(hop1, ()):
            if upstream not in direct_set and upstream not in depth_1_set:
                depth_2_set.add(upstream)

    depth_1 = sorted(depth_1_set)
    depth_2 = sorted(depth_2_set)
    impacted_upstream = sorted(depth_1_set | depth_2_set)

    public_sig_changes = sum(
        1
        for sc in symbol_changes
        if _is_public_symbol(sc.symbol_name)
        and (sc.signature_changed or sc.change_type == "removed")
    )
    new_dep_edges = sum(1 for dc in dependency_changes if dc.change_type == "added")
    drift_edges = sum(
        1 for dc in dependency_changes if dc.change_type == "added" and dc.is_architecture_drift
    )

    if drift_edges > 0 or len(impacted_upstream) >= 5 or public_sig_changes >= 2:
        risk_level: Literal["low", "medium", "high"] = "high"
    elif len(impacted_upstream) >= 2 or public_sig_changes >= 1 or new_dep_edges >= 3:
        risk_level = "medium"
    else:
        risk_level = "low"

    blast_radius = BlastRadiusSummary(
        risk_level=risk_level,
        direct_modules=sorted(direct_modules),
        impacted_upstream_modules=impacted_upstream,
        impacted_depth_1=depth_1,
        impacted_depth_2=depth_2,
        public_signature_changes=public_sig_changes,
        new_dependency_edges=new_dep_edges,
        architecture_drift_edges=drift_edges,
    )

    return StructuralDiff(
        base_sha=base_sha,
        head_sha=head_sha,
        symbol_changes=symbol_changes,
        dependency_changes=dependency_changes,
        blast_radius=blast_radius,
    )
