"""Deterministic AST architecture fitness guard preventing layer erosion and god-file drift."""

from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PYTHON_PKG_ROOT = REPO_ROOT / "forgecruise"
WEB_SRC_ROOT = REPO_ROOT / "web" / "src"

# Declarative L0 -> L4 architectural layers (lower rank = closer to pure foundation).
# Dependencies may ONLY point to the same or strictly lower rank, and the top-level
# package graph must remain a strict DAG.
LAYER_RANK: dict[str, int] = {
    # L0 Foundation: pure Pydantic contracts and Protocol ports
    "models": 0,
    "ports": 0,
    # L1 Domain & Persistence: config, specs, store, sandbox, handoff, harness
    "config": 1,
    "specs": 1,
    "store": 1,
    "workspace": 1,
    "handoff": 1,
    "harness": 1,
    # L2 Adapters & Independent Review: host/runner/ADE implementations and review orchestrator
    "hosts": 2,
    "runners": 2,
    "ade": 2,
    "review": 2,
    # L3 Orchestration: workflow state machines, repo sync, concurrent schedulers
    "engine": 3,
    "repos": 3,
    "scheduler": 3,
    "workspace_daemon": 3,
    # L4 Interface: strictly read-only FastAPI console and Typer CLI
    "api": 4,
    "cli": 4,
}

# Explicit lateral-coupling prohibitions inside L2 adapter packages.
HOST_ADAPTER_MODULES = frozenset({"github", "gitlab", "bitbucket", "local"})
HOST_SHARED_MODULES = frozenset({"common"})
RUNNER_ADAPTER_MODULES = frozenset({"codex", "antigravity", "mock"})
RUNNER_SHARED_MODULES = frozenset({"base", "prompts", "parsing"})

# Default single-file size ceiling (LOC) enforced across Python and TypeScript sources.
MAX_PYTHON_FILE_LINES = 950
MAX_WEB_FILE_LINES = 900

# Explicit, documented ratchet caps strictly <= current LOC for pre-existing heavy
# single-platform protocol adapters and the core domain-contract catalog. No new module
# or refactored core package may be added here.
PYTHON_SIZE_RATCHET_CAPS: dict[str, int] = {
    "forgecruise/hosts/bitbucket.py": 1435,  # Single-platform Bitbucket REST protocol adapter
    "forgecruise/handoff.py": 1415,  # Git fc/state orphan-branch transport & claim CAS protocol
    "forgecruise/ade/orca.py": 1312,  # Single-platform Orca CLI/JSON-RPC adapter
    "forgecruise/workspace.py": 1235,  # Git worktree sandbox, path guard & ephemeral PoC runner
    "forgecruise/hosts/github.py": 1061,  # Single-platform GitHub App JWT + gh CLI adapter
    "forgecruise/hosts/gitlab.py": 1060,  # Single-platform GitLab REST API adapter
    "forgecruise/models.py": 1054,  # Core Pydantic domain contract catalog
}


def _module_name_for_path(py_path: Path) -> str:
    rel = py_path.relative_to(REPO_ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _top_package(module_name: str) -> str:
    parts = module_name.split(".")
    return parts[1] if len(parts) >= 2 else parts[0]


def _extract_internal_imports(py_path: Path) -> list[str]:
    """Return all internal `forgecruise.*` module paths imported by `py_path`."""
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    imported: list[str] = []
    cur_mod = _module_name_for_path(py_path)
    cur_pkg_parts = cur_mod.split(".") if py_path.name == "__init__.py" else cur_mod.split(".")[:-1]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "forgecruise" or alias.name.startswith("forgecruise."):
                    imported.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                base = cur_pkg_parts[: len(cur_pkg_parts) - (node.level - 1)]
                target = ".".join([*base, node.module]) if node.module else ".".join(base)
                if target.startswith("forgecruise."):
                    imported.append(target)
            elif node.module and node.module.startswith("forgecruise."):
                imported.append(node.module)
    return imported


def find_layer_and_coupling_violations(
    module_imports: dict[str, list[str]],
) -> list[str]:
    """Validate L0-L4 dependency direction, lateral adapter isolation, and package DAG."""
    violations: list[str] = []
    pkg_graph: dict[str, set[str]] = defaultdict(set)

    for src_mod, targets in sorted(module_imports.items()):
        if src_mod == "forgecruise":
            continue
        src_pkg = _top_package(src_mod)
        if src_pkg not in LAYER_RANK:
            violations.append(
                f"Uncategorized top-level package `{src_pkg}` in `{src_mod}`: "
                "assign it explicitly in LAYER_RANK."
            )
            continue

        src_rank = LAYER_RANK[src_pkg]
        src_parts = src_mod.split(".")

        for dst_mod in targets:
            if dst_mod == "forgecruise":
                continue
            dst_pkg = _top_package(dst_mod)
            if dst_pkg not in LAYER_RANK:
                violations.append(
                    f"Import to uncategorized package `{dst_pkg}` from `{src_mod}` -> `{dst_mod}`."
                )
                continue

            # Rule 1: `forgecruise.models` must have zero internal dependencies.
            if src_pkg == "models" and dst_pkg != "models":
                violations.append(
                    f"L0 foundation invariant violated: `{src_mod}` must not import `{dst_mod}`."
                )

            # Rule 2: Dependencies must never point upward to a higher layer rank.
            dst_rank = LAYER_RANK[dst_pkg]
            if dst_rank > src_rank:
                violations.append(
                    f"Illegal upward layer dependency: `{src_mod}` (L{src_rank}) -> "
                    f"`{dst_mod}` (L{dst_rank})."
                )

            if src_pkg != dst_pkg:
                pkg_graph[src_pkg].add(dst_pkg)

            # Rule 3: No lateral adapter coupling inside `hosts/` or `runners/`.
            dst_parts = dst_mod.split(".")
            if len(src_parts) >= 3 and len(dst_parts) >= 3:
                src_sub, dst_sub = src_parts[2], dst_parts[2]
                if (
                    src_pkg == "hosts"
                    and dst_pkg == "hosts"
                    and src_sub in HOST_ADAPTER_MODULES
                    and dst_sub != src_sub
                    and dst_sub not in HOST_SHARED_MODULES
                ):
                    violations.append(
                        f"Lateral host adapter coupling forbidden: `{src_mod}` -> `{dst_mod}` "
                        "(extract shared helpers into `forgecruise.hosts.common`)."
                    )
                if (
                    src_pkg == "runners"
                    and dst_pkg == "runners"
                    and src_sub in RUNNER_ADAPTER_MODULES
                    and dst_sub != src_sub
                    and dst_sub not in RUNNER_SHARED_MODULES
                ):
                    violations.append(
                        f"Lateral runner adapter coupling forbidden: `{src_mod}` -> `{dst_mod}` "
                        "(use `forgecruise.runners.{base,prompts,parsing}`)."
                    )

    # Rule 4: Top-level package graph must be acyclic (3-color DFS).
    color: dict[str, int] = {}
    stack: list[str] = []

    def _dfs(node: str) -> None:
        color[node] = 1
        stack.append(node)
        for nxt in sorted(pkg_graph.get(node, ())):
            state = color.get(nxt, 0)
            if state == 1:
                cycle_start = stack.index(nxt)
                cycle = " -> ".join([*stack[cycle_start:], nxt])
                violations.append(f"Circular package dependency detected: {cycle}")
            elif state == 0:
                _dfs(nxt)
        stack.pop()
        color[node] = 2

    for pkg in sorted(LAYER_RANK):
        if color.get(pkg, 0) == 0:
            _dfs(pkg)

    return violations


def test_layered_dependency_direction_lateral_isolation_and_dag() -> None:
    """Enforce strict L0->L4 dependency direction, zero lateral coupling, and package DAG."""
    module_imports: dict[str, list[str]] = {}
    for py_path in sorted(PYTHON_PKG_ROOT.rglob("*.py")):
        mod_name = _module_name_for_path(py_path)
        module_imports[mod_name] = _extract_internal_imports(py_path)

    violations = find_layer_and_coupling_violations(module_imports)
    assert not violations, "Architecture guard violations:\n" + "\n".join(
        f"  - {v}" for v in violations
    )


def test_architecture_guard_catches_injected_violations() -> None:
    """Self-test proving the guard catches upward edges, lateral coupling, and cycles."""
    upward = find_layer_and_coupling_violations(
        {"forgecruise.store.schema": ["forgecruise.engine"]}
    )
    assert any("Illegal upward layer dependency" in v for v in upward)

    models_dep = find_layer_and_coupling_violations({"forgecruise.models": ["forgecruise.config"]})
    assert any("L0 foundation invariant violated" in v for v in models_dep)

    lateral_host = find_layer_and_coupling_violations(
        {"forgecruise.hosts.gitlab": ["forgecruise.hosts.github"]}
    )
    assert any("Lateral host adapter coupling forbidden" in v for v in lateral_host)

    lateral_runner = find_layer_and_coupling_violations(
        {"forgecruise.runners.antigravity": ["forgecruise.runners.codex"]}
    )
    assert any("Lateral runner adapter coupling forbidden" in v for v in lateral_runner)

    cycle = find_layer_and_coupling_violations(
        {
            "forgecruise.config.loader": ["forgecruise.specs"],
            "forgecruise.specs": ["forgecruise.config"],
        }
    )
    assert any("Circular package dependency detected" in v for v in cycle)


def test_file_size_ratchet_guard() -> None:
    """Enforce LOC ceilings across Python (`<=950`) and Web TS/TSX (`<=900`) source files."""
    violations: list[str] = []

    for py_path in sorted(PYTHON_PKG_ROOT.rglob("*.py")):
        rel = py_path.relative_to(REPO_ROOT).as_posix()
        loc = len(py_path.read_text(encoding="utf-8").splitlines())
        cap = PYTHON_SIZE_RATCHET_CAPS.get(rel, MAX_PYTHON_FILE_LINES)
        if loc > cap:
            violations.append(f"{rel}: {loc} lines exceeds ceiling {cap}")

    for cap_rel in sorted(PYTHON_SIZE_RATCHET_CAPS):
        assert (REPO_ROOT / cap_rel).is_file(), (
            f"Stale PYTHON_SIZE_RATCHET_CAPS entry `{cap_rel}` no longer exists; remove it."
        )

    for ext in ("*.ts", "*.tsx"):
        for web_path in sorted(WEB_SRC_ROOT.rglob(ext)):
            rel = web_path.relative_to(REPO_ROOT).as_posix()
            if web_path.name == "schema.d.ts" or web_path.name.endswith(".test.tsx"):
                continue
            loc = len(web_path.read_text(encoding="utf-8").splitlines())
            if loc > MAX_WEB_FILE_LINES:
                violations.append(f"{rel}: {loc} lines exceeds ceiling {MAX_WEB_FILE_LINES}")

    assert not violations, "File size ratchet guard exceeded:\n" + "\n".join(
        f"  - {v}" for v in violations
    )


def test_epistemic_reviewer_isolation_ast_guard() -> None:
    """Statically verify the Independent Reviewer package and port never accept Lessons."""
    violations: list[str] = []

    review_dir = PYTHON_PKG_ROOT / "review"
    for py_path in sorted(review_dir.rglob("*.py")):
        rel = py_path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if "lesson" in alias.name.lower():
                        violations.append(f"{rel}: forbidden lessons import `{alias.name}`")
            elif isinstance(node, ast.ImportFrom):
                mod = (node.module or "").lower()
                if "lesson" in mod or any("lesson" in a.name.lower() for a in node.names):
                    violations.append(f"{rel}: forbidden lessons import from `{node.module}`")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                all_args = [
                    *node.args.posonlyargs,
                    *node.args.args,
                    *node.args.kwonlyargs,
                ]
                if node.args.vararg is not None:
                    all_args.append(node.args.vararg)
                if node.args.kwarg is not None:
                    all_args.append(node.args.kwarg)
                for arg in all_args:
                    if "lesson" in arg.arg.lower():
                        violations.append(
                            f"{rel}:{node.lineno} `{node.name}` must not accept `{arg.arg}`"
                        )

    ports_path = PYTHON_PKG_ROOT / "ports.py"
    ports_tree = ast.parse(ports_path.read_text(encoding="utf-8"), filename=str(ports_path))
    found_run_review = False
    for node in ports_tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "AgentRunner":
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == "run_review":
                    found_run_review = True
                    all_args = [
                        *item.args.posonlyargs,
                        *item.args.args,
                        *item.args.kwonlyargs,
                    ]
                    for arg in all_args:
                        if "lesson" in arg.arg.lower():
                            violations.append(
                                f"forgecruise/ports.py: AgentRunner.run_review must not accept "
                                f"`{arg.arg}`"
                            )
                        if arg.annotation is not None:
                            ann_src = ast.unparse(arg.annotation).lower()
                            if "lesson" in ann_src:
                                violations.append(
                                    f"forgecruise/ports.py: AgentRunner.run_review parameter "
                                    f"`{arg.arg}` must not reference Lesson type `{ann_src}`"
                                )
    assert found_run_review, "Expected AgentRunner.run_review in forgecruise/ports.py"
    assert not violations, "Epistemic reviewer isolation violated:\n" + "\n".join(
        f"  - {v}" for v in violations
    )
