"""Tests for domain invariants, SQLite WAL persistence, object store, and Git-native sync."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from forgecruise.errors import (
    EvidenceInvalidError,
    OptimisticLockError,
    ProtectedPathViolationError,
    ValidationError,
)
from forgecruise.git_native import export_plan_file, import_plan_file
from forgecruise.invariants import (
    check_write_paths_against_protected,
    detect_graph_cycle,
    validate_patch_paths,
    validate_task_graph,
    verify_evidence_quad,
)
from forgecruise.models import (
    Clause,
    EvidenceBundle,
    EvidenceItem,
    EvidenceQuad,
    Plan,
    PlanDraft,
    PlanRevision,
    Project,
    TaskGraph,
    TaskNode,
)
from forgecruise.storage.object_store import InMemoryObjectStore, LocalObjectStore
from forgecruise.storage.sqlite_repo import SQLiteRepository


def _sample_revision() -> PlanRevision:
    rev = PlanRevision(
        revision_id="plan-1@r1",
        plan_id="plan-1",
        project_id="proj-1",
        seq=1,
        author="eng-a",
        title="Sample",
        clauses=[
            Clause(clause_id="C1", title="First"),
            Clause(clause_id="C2", title="Second"),
        ],
        protected_paths=["tests/", ".github/", ".forgecruise/"],
        verify_commands=["pytest"],
    )
    return rev.model_copy(
        update={
            "content_digest": rev.compute_content_digest(),
            "contract_digest": rev.compute_contract_digest(),
        }
    )


def test_sqlite_wal_and_foreign_keys_and_migrations(tmp_path: Path) -> None:
    db_file = tmp_path / "state" / "forgecruise.db"
    repo = SQLiteRepository(db_file)
    try:
        assert repo.journal_mode() == "wal"
        assert repo.foreign_keys_enabled() is True
        assert repo.schema_version() == 2

        proj = Project(project_id="p1", name="Demo", repo_path=str(tmp_path))
        repo.save_project(proj)
        assert repo.get_project("p1") is not None
    finally:
        repo.close()

    # Re-opening runs migrations idempotently and preserves data
    repo2 = SQLiteRepository(db_file)
    try:
        assert repo2.schema_version() == 2
        assert repo2.get_project("p1") is not None
    finally:
        repo2.close()


def test_local_object_store_immutability_and_corruption_detection(tmp_path: Path) -> None:
    store = LocalObjectStore(tmp_path / "objects")
    payload = b"immutable evidence artifact\n"
    digest = store.put(payload)
    assert digest.startswith("sha256:")
    assert store.exists(digest)
    assert store.verify(digest)
    assert store.get(digest) == payload
    assert digest in store.list_digests()

    # Check read-only mode (0444)
    hex_part = digest.split(":", 1)[1]
    obj_path = tmp_path / "objects" / "sha256" / hex_part[:2] / hex_part
    mode = stat.S_IMODE(obj_path.stat().st_mode)
    assert mode == 0o444

    # Simulate bit-rot corruption
    os.chmod(obj_path, 0o644)
    obj_path.write_bytes(b"corrupted bytes")
    assert store.verify(digest) is False
    with pytest.raises(EvidenceInvalidError):
        store.get(digest)


def test_protected_path_and_traversal_hard_rejection() -> None:
    protected = ["tests/", ".github/", ".forgecruise/"]
    assert check_write_paths_against_protected(["src/app.py"], protected) == ["src/app.py"]

    for bad in [
        "tests/test_core.py",
        "tests",
        ".github/workflows/ci.yml",
        ".forgecruise/plans/p1.yaml",
        "../outside.py",
        "/etc/passwd",
        ".git/hooks/pre-commit",
        "src\\windows.py",
    ]:
        with pytest.raises(ProtectedPathViolationError):
            check_write_paths_against_protected([bad], protected)

    with pytest.raises(ProtectedPathViolationError):
        check_write_paths_against_protected(
            ["src/link"], protected, symlinks={"src/link": "../../secret"}
        )

    with pytest.raises(ProtectedPathViolationError):
        validate_patch_paths(["src/other.py"], ["src/app.py"], protected)


def test_task_graph_cycle_and_clause_validation() -> None:
    rev = _sample_revision()

    # Valid diamond graph passes
    valid_graph = TaskGraph(
        graph_id="g-ok",
        run_id="run-1",
        nodes=[
            TaskNode(node_id="n1", clause_ids=["C1"], write_paths=["src/a.py"]),
            TaskNode(node_id="n2", clause_ids=["C2"], depends_on=["n1"], write_paths=["src/b.py"]),
        ],
    )
    validate_task_graph(valid_graph, rev)

    # Cycle rejected with exact cycle path
    cyclic = TaskGraph(
        graph_id="g-cyc",
        run_id="run-1",
        nodes=[
            TaskNode(node_id="A", clause_ids=["C1"], depends_on=["B"], write_paths=["src/a.py"]),
            TaskNode(node_id="B", clause_ids=["C2"], depends_on=["A"], write_paths=["src/b.py"]),
        ],
    )
    with pytest.raises(ValidationError) as exc_info:
        validate_task_graph(cyclic, rev)
    assert exc_info.value.details["cycle_path"] == ["A", "B", "A"]

    # Uncovered clause rejected
    missing = TaskGraph(
        graph_id="g-miss",
        run_id="run-1",
        nodes=[TaskNode(node_id="n1", clause_ids=["C1"], write_paths=["src/a.py"])],
    )
    with pytest.raises(ValidationError) as exc_miss:
        validate_task_graph(missing, rev)
    assert exc_miss.value.details["missing_clauses"] == ["C2"]

    # Protected write path rejected
    tamper = TaskGraph(
        graph_id="g-tamper",
        run_id="run-1",
        nodes=[TaskNode(node_id="n1", clause_ids=["C1", "C2"], write_paths=["tests/test_x.py"])],
    )
    with pytest.raises(ProtectedPathViolationError):
        validate_task_graph(tamper, rev)

    assert detect_graph_cycle({"x": ["y"], "y": ["z"], "z": ["x"]}) == ["x", "y", "z", "x"]


def test_evidence_quad_and_artifact_integrity_verification() -> None:
    store = InMemoryObjectStore()
    art = store.put(b"diff bytes")
    quad = EvidenceQuad(
        plan_version="sha256:plan1",
        candidate_commit="head1",
        target_baseline="base1",
        verifier_version="ver-v1",
    )
    bundle = EvidenceBundle(
        bundle_id="bnd-1",
        run_id="run-1",
        candidate_id="cand-1",
        quad=quad,
        protected_paths=["tests/"],
        verify_commands=["pytest"],
        task_graph_digest="sha256:graph",
        local_merge_tree_sha="tree1",
        reviewer_id="rev-bot",
        reviewer_session_id="revsess-1",
        review_passed=True,
        tests_passed=True,
        items=[
            EvidenceItem(
                evidence_id="e1",
                clause_id="C1",
                kind="diff",
                object_digest=art,
                signature="sha256:sig",
            )
        ],
    )
    bundle = bundle.model_copy(update={"bundle_digest": bundle.compute_digest()})

    # Exact 4-tuple passes
    verify_evidence_quad(bundle, quad, store)

    # Any changed tuple component fails
    for field_name, alt_val in [
        ("plan_version", "sha256:plan2"),
        ("candidate_commit", "head2"),
        ("target_baseline", "base2"),
        ("verifier_version", "ver-v2"),
    ]:
        bad_quad = quad.model_copy(update={field_name: alt_val})
        with pytest.raises(EvidenceInvalidError):
            verify_evidence_quad(bundle, bad_quad, store)

    # Corrupted object in store fails
    store.corrupt(art, b"tampered")
    with pytest.raises(EvidenceInvalidError):
        verify_evidence_quad(bundle, quad, store)


def test_git_native_yaml_and_markdown_roundtrip_and_412(tmp_path: Path) -> None:
    repo = SQLiteRepository(":memory:")
    try:
        repo.save_project(Project(project_id="p1", name="Demo", repo_path=str(tmp_path)))
        draft = PlanDraft(
            title="API Timeout Fix",
            summary="Handle null timeout safely",
            clauses=[
                Clause(clause_id="C1", title="Default fallback", acceptance_criteria=["3000ms"])
            ],
        )
        plan = repo.save_plan(
            Plan(plan_id="plan-timeout", project_id="p1", author="eng-a", draft=draft)
        )

        yaml_path = tmp_path / ".forgecruise" / "plans" / "plan-timeout.yaml"
        md_path = tmp_path / ".forgecruise" / "plans" / "plan-timeout.md"
        export_plan_file(plan, yaml_path)
        export_plan_file(plan, md_path)

        pid_y, author_y, etag_y, draft_y = import_plan_file(yaml_path)
        pid_m, author_m, etag_m, draft_m = import_plan_file(md_path)
        assert pid_y == pid_m == "plan-timeout"
        assert author_y == author_m == "eng-a"
        assert etag_y == etag_m == plan.etag
        assert draft_y.content_digest() == draft_m.content_digest() == draft.content_digest()

        # Optimistic lock conflict on stale etag returns structured diff
        updated_draft = draft.model_copy(update={"title": "Updated Title"})
        plan_v2 = repo.save_plan(
            plan.model_copy(update={"draft": updated_draft}), expected_etag=plan.etag
        )
        assert plan_v2.version == 2
        with pytest.raises(OptimisticLockError) as exc_412:
            repo.save_plan(
                plan.model_copy(
                    update={"draft": draft.model_copy(update={"title": "Stale Title"})}
                ),
                expected_etag=plan.etag,
            )
        assert exc_412.value.http_status == 412
        assert "title" in exc_412.value.details["diff"]["fields"]
    finally:
        repo.close()
