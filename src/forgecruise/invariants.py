"""Pure domain invariants for ForgeCruise 0.3.

Covers:
- Path normalization & hard protected-path write-set enforcement (Contract 1 & 2)
- TaskGraph validation (non-empty, cycle detection with path, clause coverage, write-set checks)
- Cross-plan dependency cycle detection with exact cycle path (R03)
- Immutable EvidenceQuad 4-tuple verification + ArtifactStore SHA-256 integrity verification (R08)
"""

from __future__ import annotations

import posixpath
from collections.abc import Iterable, Mapping

from forgecruise.errors import (
    EvidenceInvalidError,
    ProtectedPathViolationError,
    ValidationError,
)
from forgecruise.models import EvidenceBundle, EvidenceQuad, PlanRevision, TaskGraph
from forgecruise.ports import ArtifactStore


def normalize_repo_path(path: str) -> str:
    """Normalize a repo-relative POSIX path and reject traversal/absolute/.git escapes."""
    raw = path.strip()
    if not raw:
        raise ProtectedPathViolationError("Empty path is not allowed in path scope")
    if raw.startswith("/") or raw.startswith("\\") or (len(raw) >= 2 and raw[1] == ":"):
        raise ProtectedPathViolationError(
            f"Absolute path forbidden: {path!r}",
            details={"path": path, "reason": "absolute_path"},
        )
    if "\\" in raw:
        raise ProtectedPathViolationError(
            f"Backslash path forbidden: {path!r}",
            details={"path": path, "reason": "backslash_path"},
        )
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise ProtectedPathViolationError(
            f"Path traversal ('..') forbidden: {path!r}",
            details={"path": path, "reason": "path_traversal"},
        )
    if not parts:
        raise ProtectedPathViolationError(
            f"Root-only path forbidden: {path!r}",
            details={"path": path, "reason": "root_path"},
        )
    if ".git" in parts or any(ord(c) < 32 for c in raw) or path != raw:
        raise ProtectedPathViolationError(
            f"Access to '.git' directory is forbidden: {path!r}",
            details={"path": path, "reason": "git_internal"},
        )
    is_dir = raw.endswith("/")
    normalized = posixpath.normpath("/".join(parts))
    return f"{normalized}/" if is_dir else normalized


def paths_overlap(path_a: str, path_b: str) -> bool:
    """Return True if two normalized repo-relative paths or directory prefixes overlap."""
    a = path_a.rstrip("/")
    b = path_b.rstrip("/")
    if a == b:
        return True
    return a.startswith(f"{b}/") or b.startswith(f"{a}/")


def check_write_paths_against_protected(
    write_paths: Iterable[str],
    protected_paths: Iterable[str],
    *,
    approved_paths: Iterable[str] = (),
    symlinks: Mapping[str, str] | None = None,
) -> list[str]:
    """Validate write_paths against path rules and frozen protected_paths.

    Returns normalized write_paths on success, or raises ProtectedPathViolationError.
    """
    norm_protected = [normalize_repo_path(p) for p in protected_paths]
    normalized_writes: list[str] = []
    for raw in write_paths:
        norm = normalize_repo_path(raw)
        for prot in norm_protected:
            if paths_overlap(norm, prot) and norm not in approved_paths:
                raise ProtectedPathViolationError(
                    f"Write path {norm!r} violates frozen protected path {prot!r}",
                    details={"write_path": norm, "protected_path": prot},
                )
        normalized_writes.append(norm)

    if symlinks:
        for link_path, target in symlinks.items():
            norm_link = normalize_repo_path(link_path)
            if target.startswith("/") or ".." in target.split("/"):
                raise ProtectedPathViolationError(
                    f"Symlink {norm_link!r} escapes workspace via target {target!r}",
                    details={"link_path": norm_link, "target": target, "reason": "symlink_escape"},
                )
    return normalized_writes


def validate_patch_paths(
    changed_paths: Iterable[str],
    allowed_write_paths: Iterable[str],
    protected_paths: Iterable[str],
    *,
    approved_paths: Iterable[str] = (),
    symlinks: Mapping[str, str] | None = None,
) -> list[str]:
    """Verify every changed file is within allowed_write_paths and outside protected_paths."""
    norm_allowed = [normalize_repo_path(p) for p in allowed_write_paths]
    norm_changed = check_write_paths_against_protected(
        changed_paths,
        protected_paths,
        symlinks=symlinks,
        approved_paths=approved_paths,
    )
    for path in norm_changed:
        if not any(
            path == allowed or (allowed.endswith("/") and path.startswith(allowed))
            for allowed in norm_allowed
        ):
            raise ProtectedPathViolationError(
                f"Changed path {path!r} is outside node declared write_paths {norm_allowed}",
                details={"changed_path": path, "allowed_write_paths": norm_allowed},
            )
    return norm_changed


def detect_graph_cycle(adjacency: Mapping[str, Iterable[str]]) -> list[str] | None:
    """Detect a directed cycle using deterministic DFS.

    Returns the cycle node sequence (e.g. ['A', 'B', 'A']) if a cycle exists, else None.
    """
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=visited
    stack: list[str] = []

    all_nodes = sorted(set(adjacency.keys()) | {v for vs in adjacency.values() for v in vs})

    def dfs(node: str) -> list[str] | None:
        state[node] = 1
        stack.append(node)
        for nxt in sorted(adjacency.get(node, ())):
            nxt_state = state.get(nxt, 0)
            if nxt_state == 1:
                idx = stack.index(nxt)
                return stack[idx:] + [nxt]
            if nxt_state == 0:
                cycle = dfs(nxt)
                if cycle is not None:
                    return cycle
        stack.pop()
        state[node] = 2
        return None

    for node in all_nodes:
        if state.get(node, 0) == 0:
            cycle = dfs(node)
            if cycle is not None:
                return cycle
    return None


def validate_task_graph(graph: TaskGraph, revision: PlanRevision) -> None:
    """Validate TaskGraph invariants before scheduling (Contract 2 & R04).

    Checks:
    1. Non-empty node list and unique node IDs.
    2. All depends_on references exist and graph is acyclic (reports cycle path).
    3. Every node declares non-empty clause_ids referencing valid revision clauses,
       and every revision clause is covered by at least one node.
    4. Every node's read_paths are valid relative paths (no traversal/.git),
       and write_paths do not violate protected_paths.
    """
    if not graph.nodes:
        raise ValidationError("TaskGraph must contain at least one node")

    node_ids: set[str] = set()
    for node in graph.nodes:
        if node.node_id in node_ids:
            raise ValidationError(
                f"Duplicate node_id in TaskGraph: {node.node_id!r}",
                details={"node_id": node.node_id},
            )
        node_ids.add(node.node_id)

    adjacency: dict[str, list[str]] = {}
    for node in graph.nodes:
        for dep in node.depends_on:
            if dep not in node_ids:
                raise ValidationError(
                    f"TaskNode {node.node_id!r} depends on unknown node {dep!r}",
                    details={"node_id": node.node_id, "unknown_dep": dep},
                )
        adjacency[node.node_id] = list(node.depends_on)

    cycle = detect_graph_cycle(adjacency)
    if cycle is not None:
        raise ValidationError(
            f"TaskGraph contains dependency cycle: {' -> '.join(cycle)}",
            details={"cycle_path": cycle},
        )

    revision_clause_ids = {c.clause_id for c in revision.clauses}
    covered_clauses: set[str] = set()
    for node in graph.nodes:
        if not node.clause_ids:
            raise ValidationError(
                f"TaskNode {node.node_id!r} must map to at least one clause",
                details={"node_id": node.node_id},
            )
        unknown = set(node.clause_ids) - revision_clause_ids
        if unknown:
            raise ValidationError(
                f"TaskNode {node.node_id!r} references unknown clauses: {sorted(unknown)}",
                details={"node_id": node.node_id, "unknown_clauses": sorted(unknown)},
            )
        covered_clauses.update(node.clause_ids)

        for rpath in node.read_paths:
            normalize_repo_path(rpath)
        check_write_paths_against_protected(
            node.write_paths, revision.protected_paths, approved_paths=revision.approved_paths
        )

    missing_clauses = sorted(revision_clause_ids - covered_clauses)
    if missing_clauses:
        raise ValidationError(
            f"TaskGraph leaves revision clauses uncovered: {missing_clauses}",
            details={"missing_clauses": missing_clauses},
        )


def verify_evidence_quad(
    bundle: EvidenceBundle,
    expected_quad: EvidenceQuad,
    artifact_store: ArtifactStore,
) -> None:
    """Verify immutable 4-tuple evidence binding and content-addressed artifact integrity."""
    if not bundle.valid:
        raise EvidenceInvalidError(
            f"EvidenceBundle {bundle.bundle_id!r} is invalidated: {bundle.invalidation_reason}",
            details={
                "bundle_id": bundle.bundle_id,
                "invalidation_reason": bundle.invalidation_reason,
            },
        )

    expected_digest = bundle.compute_digest()
    if bundle.bundle_digest != expected_digest:
        raise EvidenceInvalidError(
            f"EvidenceBundle {bundle.bundle_id!r} digest mismatch",
            details={
                "bundle_id": bundle.bundle_id,
                "stored_digest": bundle.bundle_digest,
                "computed_digest": expected_digest,
            },
        )

    mismatches: dict[str, dict[str, str]] = {}
    for field in ("plan_version", "candidate_commit", "target_baseline", "verifier_version"):
        actual_val = getattr(bundle.quad, field)
        expected_val = getattr(expected_quad, field)
        if actual_val != expected_val:
            mismatches[field] = {"bundle": actual_val, "expected": expected_val}

    if mismatches:
        raise EvidenceInvalidError(
            f"EvidenceBundle {bundle.bundle_id!r} quad binding mismatch",
            details={"bundle_id": bundle.bundle_id, "mismatches": mismatches},
        )

    if not bundle.review_passed or not bundle.tests_passed:
        raise EvidenceInvalidError(
            f"EvidenceBundle {bundle.bundle_id!r} does not have passing review and tests",
            details={
                "bundle_id": bundle.bundle_id,
                "review_passed": bundle.review_passed,
                "tests_passed": bundle.tests_passed,
            },
        )

    for item in bundle.items:
        if not artifact_store.exists(item.object_digest):
            raise EvidenceInvalidError(
                f"Evidence artifact missing from object store: {item.object_digest}",
                details={"bundle_id": bundle.bundle_id, "missing_digest": item.object_digest},
            )
        if not artifact_store.verify(item.object_digest):
            raise EvidenceInvalidError(
                f"Evidence artifact integrity check failed: {item.object_digest}",
                details={"bundle_id": bundle.bundle_id, "corrupted_digest": item.object_digest},
            )
