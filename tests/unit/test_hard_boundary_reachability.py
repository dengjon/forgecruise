"""Unit tests for FIX-041 static boundary-anchor conflict diagnostics on review pauses."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
from forgecruise.config import (
    BoundaryPolicyConfig,
    HostKind,
    ProjectConfig,
    RunnerKind,
    save_config,
)
from forgecruise.engine import _convergence_ops as conv_ops
from forgecruise.engine._coding import SpecImmutabilityGuard
from forgecruise.engine.convergence import ConvergenceConfig
from forgecruise.engine.workflow import WorkflowEngine
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    AllowedPathsMode,
    CodingRequest,
    CodingResult,
    FindingDisposition,
    FindingSeverity,
    HandoffStage,
    Lesson,
    NeedsHumanGate,
    ReviewFinding,
    ReviewRequest,
    ReviewResult,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecKind,
    SpecStatus,
    compute_spec_sha,
)
from forgecruise.models import TestIntegrityMode as IntegrityMode
from forgecruise.ports import AgentRunner
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import (
    MAX_ANCHOR_CONFLICT_CANDIDATE_PATHS,
    MAX_ANCHOR_CONFLICT_FINDINGS_SCANNED,
    MAX_ANCHOR_CONFLICT_ITEMS,
    MAX_ANCHOR_CONFLICT_PAYLOAD_BYTES,
    GitWorktreeSandbox,
    WorkspaceError,
    _lookup_pinned_blobs_batch,
    analyze_review_boundary_anchor_conflicts,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "app").mkdir(parents=True, exist_ok=True)
    (repo / "app" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "other").mkdir(parents=True, exist_ok=True)
    (repo / "other" / "helper.py").write_text("OTHER = 1\n", encoding="utf-8")
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "test_existing.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    (repo / "tests" / "conftest.py").write_text("# conftest\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (repo / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: ci\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: initial commit")
    return _git(repo, "rev-parse", "HEAD")


def _make_finding(
    *,
    fid: str = "run-001-converge-r0-f1",
    round_num: int = 0,
    severity: FindingSeverity = FindingSeverity.MAJOR,
    file_path: str | None = "app/core.py",
    title: str = "Blocking issue",
    disposition: FindingDisposition = FindingDisposition.ACTIVE,
) -> ReviewFinding:
    return ReviewFinding(
        id=fid,
        run_id="run-001",
        round_num=round_num,
        severity=severity,
        category="correctness",
        file_path=file_path,
        line=1,
        title=title,
        detail="Detailed explanation.",
        disposition=disposition,
    )


def _make_spec(
    *,
    spec_id: str = "FIX-410",
    slug: str = "anchor-diag",
    kind: SpecKind = SpecKind.FIX,
    allowed_paths: list[str] | None = None,
    authorized_protected_paths: list[str] | None = None,
    promote_from: str | None = None,
    target_branch: str = "main",
) -> SpecContract:
    return SpecContract(
        id=spec_id,
        slug=slug,
        title="Anchor diagnostic test spec",
        kind=kind,
        status=SpecStatus.ACTIVE,
        target_branch=target_branch,
        promote_from=promote_from,
        allowed_paths=["app/"] if allowed_paths is None else allowed_paths,
        authorized_protected_paths=authorized_protected_paths or [],
        body_markdown="## Goal\nTest static anchor conflict diagnostics.\n",
    )


class _DummyRunner(AgentRunner):
    def __init__(self, *, edit_on_autofix: bool = False) -> None:
        self.edit_on_autofix = edit_on_autofix
        self.coding_calls: list[CodingRequest] = []

    def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
        del lessons
        self.coding_calls.append(request)
        if self.edit_on_autofix:
            target = request.worktree_path / "app" / "core.py"
            target.write_text(f"VALUE = {request.round_num + 10}\n", encoding="utf-8")
        return CodingResult(summary="dummy coding", duration_ms=1)

    def run_review(self, request: ReviewRequest) -> ReviewResult:
        del request
        return ReviewResult(summary="dummy review", findings=[], duration_ms=1)


def _build_engine_fixture(
    tmp_path: Path,
    *,
    protected_paths: list[str] | None = None,
    boundary_policy: BoundaryPolicyConfig | None = None,
    runner: AgentRunner | None = None,
) -> tuple[WorkflowEngine, RuntimeStore, FilesystemSpecStore, Path, str]:
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)
    cfg = ProjectConfig(
        project_name="anchor-diag-test",
        host=HostKind.LOCAL,
        runner=RunnerKind.MOCK,
        protected_paths=(
            [".github/", ".forgecruise/"] if protected_paths is None else list(protected_paths)
        ),
        boundary_policy=boundary_policy
        or BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.HARD,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
        default_verify_cmd="true",
    )
    save_config(repo, cfg)
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    db_path = tmp_path / "state" / "runtime.db"
    store = RuntimeStore(db_path)
    sandbox = GitWorktreeSandbox(
        repo,
        protected_paths=cfg.protected_paths,
        boundary_policy=cfg.boundary_policy,
    )
    host = LocalGitAdapter(repo, store)
    eff_runner = runner or _DummyRunner()
    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=eff_runner,
        host=host,
    )
    return engine, store, spec_store, repo, base_sha


def _create_run(
    store: RuntimeStore,
    spec: SpecContract,
    *,
    worktree_path: Path,
    base_sha: str,
    run_id: str = "run-001",
) -> RunRecord:
    store.upsert_spec(spec)
    return store.create_run(
        RunRecord(
            id=run_id,
            spec_id=spec.id,
            phase=RunPhase.IN_REVIEW,
            stage=RunStage.FULL,
            branch_name=f"fc/{spec.id}-{spec.slug}",
            target_branch=spec.target_branch,
            worktree_path=str(worktree_path),
            base_sha=base_sha,
            head_sha=base_sha,
        )
    )


def _latest_needs_human_event(store: RuntimeStore, run_id: str) -> tuple[str, dict[str, Any]]:
    events = store.list_events_by_types(["run.needs_human"], run_ids=[run_id])
    assert events, f"Expected run.needs_human event for {run_id}"
    return events[-1].message, events[-1].payload


def _raw_needs_human_payload_json(db_path: Path, run_id: str) -> str:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT payload_json FROM events WHERE run_id = ? AND event_type = 'run.needs_human' "
            "ORDER BY id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        assert row is not None
        return str(row[0])
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. Unchanged No-Conflict Pauses (Bit-for-Bit Identical)
# ---------------------------------------------------------------------------


def test_no_conflict_pauses_are_bit_for_bit_unchanged(tmp_path: Path) -> None:
    engine, store, spec_store, repo, base_sha = _build_engine_fixture(
        tmp_path,
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.ADVISORY,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
    )
    try:
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="no-conflict",
            title="No conflict spec",
            allowed_paths=["app/"],
        )
        guard = SpecImmutabilityGuard(spec_store, spec)
        # Advisory mode: non-protected path outside allowed_paths MUST NOT trigger hard conflict.
        findings = [
            _make_finding(fid="f-in-scope", file_path="app/core.py", title="In-scope bug"),
            _make_finding(fid="f-advisory", file_path="other/helper.py", title="Advisory bug"),
        ]
        run1 = _create_run(store, spec, worktree_path=repo, base_sha=base_sha, run_id="run-stagn")
        paused1 = conv_ops.check_review_autofix_gate(
            engine.runtime,
            spec=spec,
            eval_spec=spec,
            run=run1,
            round_num=1,
            blocking=findings,
            counts=[2, 2],
            fingerprints=[{"fp1", "fp2"}, {"fp1", "fp2"}],
            allow_autofix=True,
            max_autofix_rounds=2,
            handoff_stage=HandoffStage.CONVERGE,
            stop_event=None,
            worktree_path=repo,
            base_sha=base_sha,
            immutability_guard=guard,
        )
        assert paused1 is not None
        assert paused1.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        msg1, payload1 = _latest_needs_human_event(store, run1.id)
        assert paused1.status_reason == msg1
        assert "Static boundary-anchor diagnostic" not in paused1.status_reason
        assert set(payload1.keys()) == {"gate", "suggested_cli", "pause_revision"}

        # Compare against baseline without enrichment (using only in-scope finding under HARD mode)
        engine.runtime.sandbox.boundary_policy = BoundaryPolicyConfig(  # type: ignore[attr-defined]
            allowed_paths_mode=AllowedPathsMode.HARD,
            test_integrity_mode=IntegrityMode.AUDIT,
        )
        run2 = _create_run(store, spec, worktree_path=repo, base_sha=base_sha, run_id="run-budget")
        paused2 = conv_ops.check_review_autofix_gate(
            engine.runtime,
            spec=spec,
            eval_spec=spec,
            run=run2,
            round_num=2,
            blocking=[findings[0]],
            counts=[1],
            fingerprints=[{"fp1"}],
            allow_autofix=True,
            max_autofix_rounds=2,
            handoff_stage=HandoffStage.CONVERGE,
            stop_event=None,
            worktree_path=repo,
            base_sha=base_sha,
            immutability_guard=guard,
        )
        assert paused2 is not None
        expected_budget_reason = (
            "Circuit breaker tripped after 2 autofix round(s) (converge 2/2); "
            "unresolved review findings: In-scope bug"
        )
        assert paused2.status_reason == expected_budget_reason
        msg2, payload2 = _latest_needs_human_event(store, run2.id)
        assert msg2 == expected_budget_reason
        assert set(payload2.keys()) == {"gate", "suggested_cli", "pause_revision"}

        # Review zero-diff Auto-Fix pause with authorized protected path -> bit-for-bit unchanged
        auth_spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="authorized-protected",
            title="Authorized protected spec",
            allowed_paths=["app/"],
            authorized_protected_paths=[".github/workflows/ci.yml"],
        )
        auth_guard = SpecImmutabilityGuard(spec_store, auth_spec)
        auth_findings = [
            _make_finding(fid="f-auth", file_path=".github/workflows/ci.yml", title="CI tweak")
        ]
        run3 = _create_run(store, auth_spec, worktree_path=repo, base_sha=base_sha, run_id="run-zd")
        cfg = ConvergenceConfig(
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
            max_autofix_rounds=2,
            verify_cmd="true",
            coding_runner=_DummyRunner(edit_on_autofix=False),
            review_runner=_DummyRunner(edit_on_autofix=False),
        )
        ok3, paused3, _ = conv_ops.handle_review_failure_and_autofix(
            engine.runtime,
            engine.coding_executor,
            spec=auth_spec,
            eval_spec=auth_spec,
            spec_sha=compute_spec_sha(auth_spec),
            run=run3,
            worktree_path=repo,
            base_sha=base_sha,
            round_num=0,
            blocking=auth_findings,
            counts=[1],
            fingerprints=[{"fp-auth"}],
            prior_ledger_closed=[False],
            active_lessons=[],
            immutability_guard=auth_guard,
            cfg=cfg,
        )
        assert ok3 is False
        expected_zd = (
            "Convergence guard tripped: Auto-Fix round 1 made "
            "zero worktree changes after review failure."
        )
        assert paused3.status_reason == expected_zd
        msg3, payload3 = _latest_needs_human_event(store, run3.id)
        assert msg3 == expected_zd
        assert set(payload3.keys()) == {"gate", "suggested_cli", "pause_revision"}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Mixed Anchors: No Early Stop + Enriches All Three Existing Review Pauses
# ---------------------------------------------------------------------------


def test_mixed_anchors_no_early_stop_and_enriches_all_three_review_pauses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _DummyRunner(edit_on_autofix=False)
    engine, store, spec_store, repo, base_sha = _build_engine_fixture(
        tmp_path,
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.HARD,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
        runner=runner,
    )
    try:
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="mixed-anchors",
            title="Mixed anchor spec",
            allowed_paths=["app/"],
        )
        guard = SpecImmutabilityGuard(spec_store, spec)
        mixed_findings = [
            _make_finding(fid="f-in-scope", file_path="app/core.py", title="In-scope issue"),
            _make_finding(
                fid="f-protected",
                file_path=".github/workflows/ci.yml",
                title="Protected workflow issue",
            ),
            _make_finding(
                fid="f-outside",
                file_path="other/helper.py",
                title="Outside allowed issue",
            ),
        ]

        # A. Round 0 with mixed anchors MUST NOT stop early or invoke analyzer eagerly.
        analyze_calls = 0
        real_analyze = conv_ops.analyze_review_boundary_anchor_conflicts

        def _spy_analyze(*args: Any, **kwargs: Any) -> Any:
            nonlocal analyze_calls
            analyze_calls += 1
            return real_analyze(*args, **kwargs)

        monkeypatch.setattr(conv_ops, "analyze_review_boundary_anchor_conflicts", _spy_analyze)

        run_r0 = _create_run(store, spec, worktree_path=repo, base_sha=base_sha, run_id="run-r0")
        paused_r0 = conv_ops.check_review_autofix_gate(
            engine.runtime,
            spec=spec,
            eval_spec=spec,
            run=run_r0,
            round_num=0,
            blocking=mixed_findings,
            counts=[3],
            fingerprints=[{"a", "b", "c"}],
            allow_autofix=True,
            max_autofix_rounds=2,
            handoff_stage=HandoffStage.CONVERGE,
            stop_event=None,
            worktree_path=repo,
            base_sha=base_sha,
            immutability_guard=guard,
        )
        assert paused_r0 is None
        assert analyze_calls == 0

        # B. Pause #1: Review stagnation pause
        run_stag = _create_run(store, spec, worktree_path=repo, base_sha=base_sha, run_id="run-st")
        paused_stag = conv_ops.check_review_autofix_gate(
            engine.runtime,
            spec=spec,
            eval_spec=spec,
            run=run_stag,
            round_num=1,
            blocking=mixed_findings,
            counts=[3, 3],
            fingerprints=[{"a", "b", "c"}, {"a", "b", "c"}],
            allow_autofix=True,
            max_autofix_rounds=2,
            handoff_stage=HandoffStage.CONVERGE,
            stop_event=None,
            worktree_path=repo,
            base_sha=base_sha,
            immutability_guard=guard,
        )
        assert paused_stag is not None
        assert analyze_calls == 1
        assert "Static boundary-anchor diagnostic" in paused_stag.status_reason
        assert "static hard boundary policy" in paused_stag.status_reason
        assert "in-scope caller/callee" in paused_stag.status_reason
        assert "approve-boundary" not in paused_stag.status_reason
        _, stag_payload = _latest_needs_human_event(store, run_stag.id)
        diag_stag = stag_payload["boundary_anchor_conflicts"]
        assert diag_stag == {
            "unauthorized_protected": [".github/workflows/ci.yml"],
            "outside_allowed": ["other/helper.py"],
            "anchor_conflict_finding_ids": ["f-protected", "f-outside"],
            "truncated": False,
        }

        # C. Pause #2: Review max-autofix budget exhaustion pause
        run_max = _create_run(store, spec, worktree_path=repo, base_sha=base_sha, run_id="run-max")
        paused_max = conv_ops.check_review_autofix_gate(
            engine.runtime,
            spec=spec,
            eval_spec=spec,
            run=run_max,
            round_num=2,
            blocking=mixed_findings,
            counts=[4, 3, 2],
            fingerprints=[{"a", "b", "c", "d"}, {"a", "b", "c"}, {"a", "b"}],
            allow_autofix=True,
            max_autofix_rounds=2,
            handoff_stage=HandoffStage.CONVERGE,
            stop_event=None,
            worktree_path=repo,
            base_sha=base_sha,
            immutability_guard=guard,
        )
        assert paused_max is not None
        assert analyze_calls == 2
        assert "Circuit breaker tripped after 2 autofix round(s)" in paused_max.status_reason
        assert "Static boundary-anchor diagnostic" in paused_max.status_reason
        _, max_payload = _latest_needs_human_event(store, run_max.id)
        assert max_payload["boundary_anchor_conflicts"] == diag_stag

        # D. Pause #3: Review zero-diff Auto-Fix stagnation pause (lazy only when zero diff!)
        run_zd = _create_run(store, spec, worktree_path=repo, base_sha=base_sha, run_id="run-zd")
        cfg = ConvergenceConfig(
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
            max_autofix_rounds=2,
            verify_cmd="true",
            coding_runner=runner,
            review_runner=runner,
        )
        ok_zd, paused_zd, next_round = conv_ops.handle_review_failure_and_autofix(
            engine.runtime,
            engine.coding_executor,
            spec=spec,
            eval_spec=spec,
            spec_sha=compute_spec_sha(spec),
            run=run_zd,
            worktree_path=repo,
            base_sha=base_sha,
            round_num=0,
            blocking=mixed_findings,
            counts=[3],
            fingerprints=[{"a", "b", "c"}],
            prior_ledger_closed=[False],
            active_lessons=[],
            immutability_guard=guard,
            cfg=cfg,
        )
        assert ok_zd is False
        assert next_round == 1
        assert analyze_calls == 3
        assert "zero worktree changes after review failure" in paused_zd.status_reason
        assert "Static boundary-anchor diagnostic" in paused_zd.status_reason
        _, zd_payload = _latest_needs_human_event(store, run_zd.id)
        assert zd_payload["boundary_anchor_conflicts"] == diag_stag

        # E. When Auto-Fix DOES make edits, zero-diff enricher MUST NOT run!
        runner.edit_on_autofix = True
        run_edit = _create_run(store, spec, worktree_path=repo, base_sha=base_sha, run_id="run-ed")
        ok_edit, _after_edit, _ = conv_ops.handle_review_failure_and_autofix(
            engine.runtime,
            engine.coding_executor,
            spec=spec,
            eval_spec=spec,
            spec_sha=compute_spec_sha(spec),
            run=run_edit,
            worktree_path=repo,
            base_sha=base_sha,
            round_num=0,
            blocking=mixed_findings,
            counts=[3],
            fingerprints=[{"a", "b", "c"}],
            prior_ledger_closed=[False],
            active_lessons=[],
            immutability_guard=guard,
            cfg=cfg,
        )
        assert ok_edit is True
        assert analyze_calls == 3
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. Unknown / Missing / Malformed / Guard-Relative Anchors Safely Ignored
# ---------------------------------------------------------------------------


def test_malformed_unsafe_noncanonical_and_guard_relative_anchors_rejected_before_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)
    spec = _make_spec(allowed_paths=["app/"])
    guard_rel = Path("specs/active/FIX-410-anchor-diag/spec.md")

    lookup_calls: list[list[str]] = []

    def _spy_lookup(
        worktree_path: Path,
        ref: str,
        literal_paths: list[str],
        **kwargs: Any,
    ) -> dict[str, tuple[str | None, str | None]]:
        lookup_calls.append(list(literal_paths))
        return _lookup_pinned_blobs_batch(worktree_path, ref, literal_paths, **kwargs)

    monkeypatch.setattr("forgecruise.workspace.boundaries._lookup_pinned_blobs_batch", _spy_lookup)

    invalid_paths: list[str | None] = [
        None,
        "",
        "   ",
        "other/\x00secret.py",
        "other/line\nbreak.py",
        "other/\x1b[31mred.py",
        "other/\x7fdel.py",
        "C:/other/win.py",
        "d:relative_drive.py",
        "other/",
        ".github/",
        "../outside.py",
        "app/../other/escape.py",
        "/etc/passwd",
        ".git/config",
        ".GIT/HEAD",
        "other/*.py",
        "other/file?.py",
        "other/[ab].py",
        "other/a]b.py",
        "./other/helper.py",
        "other//helper.py",
        "other/./helper.py",
        "other\\helper.py",
        " other/helper.py",
        "other/helper.py ",
        "other/cafe\u0301.py",  # NFD non-canonical unicode
        ".",
        guard_rel.as_posix(),
    ]
    findings = [
        _make_finding(fid=f"bad-{idx}", file_path=path) for idx, path in enumerate(invalid_paths)
    ]
    # Also include non-blocking / refuted findings pointing at protected paths
    findings.append(
        _make_finding(
            fid="minor-prot",
            severity=FindingSeverity.MINOR,
            file_path=".github/workflows/ci.yml",
        )
    )
    findings.append(
        _make_finding(
            fid="refuted-prot",
            disposition=FindingDisposition.REFUTED_BY_VERIFIER,
            file_path=".github/workflows/ci.yml",
        )
    )

    report = analyze_review_boundary_anchor_conflicts(
        findings=findings,
        eval_spec=spec,
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=BoundaryPolicyConfig(allowed_paths_mode=AllowedPathsMode.HARD),
        worktree_path=repo,
        base_sha=base_sha,
        excluded_paths=(guard_rel,),
    )
    assert report.has_conflicts is False
    assert report.unauthorized_protected == ()
    assert report.outside_allowed == ()
    assert report.anchor_conflict_finding_ids == ()
    assert report.event_payload == {}
    # No valid candidates survived -> ZERO Git lookups executed.
    assert lookup_calls == []

    # Mix invalid anchors with one valid conflicting anchor -> only valid path reaches lookup
    mixed_with_valid = [
        *findings,
        _make_finding(fid="valid-out", file_path="other/helper.py"),
    ]
    mixed_report = analyze_review_boundary_anchor_conflicts(
        findings=mixed_with_valid,
        eval_spec=spec,
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=BoundaryPolicyConfig(allowed_paths_mode=AllowedPathsMode.HARD),
        worktree_path=repo,
        base_sha=base_sha,
        excluded_paths=(guard_rel,),
    )
    assert mixed_report.has_conflicts is True
    assert mixed_report.outside_allowed == ("other/helper.py",)
    assert mixed_report.anchor_conflict_finding_ids == ("valid-out",)
    assert lookup_calls == [["other/helper.py"]]


# ---------------------------------------------------------------------------
# 4. Overlapping Rules Subtracted BEFORE Truncation (Disjoint Buckets)
# ---------------------------------------------------------------------------


def test_overlapping_protected_subtracted_from_outside_allowed_before_truncation(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)
    spec = _make_spec(allowed_paths=["app/"])

    # 12 paths matching BOTH protected_paths AND outside allowed_paths, plus 2 outside_allowed
    findings: list[ReviewFinding] = []
    for idx in range(12):
        findings.append(
            _make_finding(
                fid=f"prot-{idx:02d}",
                file_path=f".github/workflows/w{idx:02d}.yml",
            )
        )
    findings.append(_make_finding(fid="out-01", file_path="other/only_outside_1.py"))
    findings.append(_make_finding(fid="out-02", file_path="other/only_outside_2.py"))

    report = analyze_review_boundary_anchor_conflicts(
        findings=findings,
        eval_spec=spec,
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=BoundaryPolicyConfig(allowed_paths_mode=AllowedPathsMode.HARD),
        worktree_path=repo,
        base_sha=base_sha,
    )
    assert report.has_conflicts is True
    assert report.truncated is True
    assert len(report.unauthorized_protected) == MAX_ANCHOR_CONFLICT_ITEMS
    # Disjointness: zero overlap between unauthorized_protected and outside_allowed
    assert not (set(report.unauthorized_protected) & set(report.outside_allowed))
    # Subtracted BEFORE truncation -> the 2 non-protected outside_allowed paths are preserved!
    assert report.outside_allowed == ("other/only_outside_1.py", "other/only_outside_2.py")
    assert all(p.startswith(".github/") for p in report.unauthorized_protected)


# ---------------------------------------------------------------------------
# 5. Base-Relative Test Status Under test_integrity_mode=HARD & Fail-Safe Fallbacks
# ---------------------------------------------------------------------------


def test_base_relative_test_status_and_failed_lookup_suppresses_only_test_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)
    # Create a brand-new test file on disk in the worktree (NOT committed at base_sha!)
    (repo / "tests" / "test_newly_added.py").write_text(
        "def test_new():\n    assert True\n", encoding="utf-8"
    )

    spec = _make_spec(allowed_paths=["app/"])
    policy = BoundaryPolicyConfig(
        allowed_paths_mode=AllowedPathsMode.ADVISORY,
        test_integrity_mode=IntegrityMode.HARD,
    )

    # A. Existing test at base_sha IS flagged; newly added test absent at base_sha is NOT flagged
    #    even though it exists in the worktree!
    findings = [
        _make_finding(fid="f-existing-test", file_path="tests/test_existing.py"),
        _make_finding(fid="f-new-test", file_path="tests/test_newly_added.py"),
    ]
    report = analyze_review_boundary_anchor_conflicts(
        findings=findings,
        eval_spec=spec,
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=policy,
        worktree_path=repo,
        base_sha=base_sha,
    )
    assert report.has_conflicts is True
    assert report.base_lookup_failed is False
    assert report.unauthorized_protected == ("tests/test_existing.py",)
    assert report.outside_allowed == ()
    assert report.anchor_conflict_finding_ids == ("f-existing-test",)

    # Only newly added test file -> zero conflicts
    report_new_only = analyze_review_boundary_anchor_conflicts(
        findings=[_make_finding(fid="f-new-only", file_path="tests/test_newly_added.py")],
        eval_spec=spec,
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=policy,
        worktree_path=repo,
        base_sha=base_sha,
    )
    assert report_new_only.has_conflicts is False

    # B. Failed/unknown base lookup suppresses ONLY test_paths while keeping
    #    verification_control_paths and protected_paths HARD!
    def _failing_lookup(*args: Any, **kwargs: Any) -> dict[str, tuple[str | None, str | None]]:
        raise WorkspaceError("simulated ls-tree failure")

    monkeypatch.setattr(
        "forgecruise.workspace.boundaries._lookup_pinned_blobs_batch", _failing_lookup
    )
    mixed_policy_findings = [
        _make_finding(fid="f-test", file_path="tests/test_existing.py"),
        _make_finding(fid="f-conftest", file_path="tests/conftest.py"),
        _make_finding(fid="f-pyproject", file_path="pyproject.toml"),
        _make_finding(fid="f-gh", file_path=".github/workflows/ci.yml"),
    ]
    degraded = analyze_review_boundary_anchor_conflicts(
        findings=mixed_policy_findings,
        eval_spec=spec,
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=policy,
        worktree_path=repo,
        base_sha=base_sha,
    )
    assert degraded.base_lookup_failed is True
    assert degraded.has_conflicts is True
    # tests/test_existing.py suppressed because base lookup failed;
    # verification_control_paths and protected_paths remain HARD!
    assert "tests/test_existing.py" not in degraded.unauthorized_protected
    assert set(degraded.unauthorized_protected) == {
        ".github/workflows/ci.yml",
        "pyproject.toml",
        "tests/conftest.py",
    }
    assert set(degraded.anchor_conflict_finding_ids) == {"f-gh", "f-pyproject", "f-conftest"}


def test_enrichment_exception_falls_back_verbatim_on_all_three_review_pauses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _DummyRunner(edit_on_autofix=False)
    engine, store, spec_store, repo, base_sha = _build_engine_fixture(
        tmp_path,
        runner=runner,
    )
    try:
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="fallback-exc",
            title="Fallback exception spec",
            allowed_paths=["app/"],
        )
        guard = SpecImmutabilityGuard(spec_store, spec)
        findings = [
            _make_finding(fid="f-prot", file_path=".github/workflows/ci.yml", title="CI bug")
        ]

        def _explode(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("unexpected analyzer crash")

        monkeypatch.setattr(conv_ops, "analyze_review_boundary_anchor_conflicts", _explode)

        # 1. Stagnation fallback
        run1 = _create_run(store, spec, worktree_path=repo, base_sha=base_sha, run_id="run-fb-1")
        paused1 = conv_ops.check_review_autofix_gate(
            engine.runtime,
            spec=spec,
            eval_spec=spec,
            run=run1,
            round_num=1,
            blocking=findings,
            counts=[1, 1],
            fingerprints=[{"a"}, {"a"}],
            allow_autofix=True,
            max_autofix_rounds=2,
            handoff_stage=HandoffStage.CONVERGE,
            stop_event=None,
            worktree_path=repo,
            base_sha=base_sha,
            immutability_guard=guard,
        )
        assert paused1 is not None
        assert "Static boundary-anchor diagnostic" not in paused1.status_reason
        _, payload1 = _latest_needs_human_event(store, run1.id)
        assert set(payload1.keys()) == {"gate", "suggested_cli", "pause_revision"}

        # 2. Max-autofix fallback
        run2 = _create_run(store, spec, worktree_path=repo, base_sha=base_sha, run_id="run-fb-2")
        paused2 = conv_ops.check_review_autofix_gate(
            engine.runtime,
            spec=spec,
            eval_spec=spec,
            run=run2,
            round_num=2,
            blocking=findings,
            counts=[1],
            fingerprints=[{"a"}],
            allow_autofix=True,
            max_autofix_rounds=2,
            handoff_stage=HandoffStage.CONVERGE,
            stop_event=None,
            worktree_path=repo,
            base_sha=base_sha,
            immutability_guard=guard,
        )
        assert paused2 is not None
        assert paused2.status_reason == (
            "Circuit breaker tripped after 2 autofix round(s) (converge 2/2); "
            "unresolved review findings: CI bug"
        )
        _, payload2 = _latest_needs_human_event(store, run2.id)
        assert set(payload2.keys()) == {"gate", "suggested_cli", "pause_revision"}

        # 3. Zero-diff Auto-Fix fallback
        run3 = _create_run(store, spec, worktree_path=repo, base_sha=base_sha, run_id="run-fb-3")
        cfg = ConvergenceConfig(
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
            max_autofix_rounds=2,
            verify_cmd="true",
            coding_runner=runner,
            review_runner=runner,
        )
        ok3, paused3, _ = conv_ops.handle_review_failure_and_autofix(
            engine.runtime,
            engine.coding_executor,
            spec=spec,
            eval_spec=spec,
            spec_sha=compute_spec_sha(spec),
            run=run3,
            worktree_path=repo,
            base_sha=base_sha,
            round_num=0,
            blocking=findings,
            counts=[1],
            fingerprints=[{"a"}],
            prior_ledger_closed=[False],
            active_lessons=[],
            immutability_guard=guard,
            cfg=cfg,
        )
        assert ok3 is False
        assert paused3.status_reason == (
            "Convergence guard tripped: Auto-Fix round 1 made "
            "zero worktree changes after review failure."
        )
        _, payload3 = _latest_needs_human_event(store, run3.id)
        assert set(payload3.keys()) == {"gate", "suggested_cli", "pause_revision"}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 6. Promotion Spec Uses eval_spec Member Boundary Envelope (Not Raw spec.allowed_paths=[])
# ---------------------------------------------------------------------------


def test_promotion_spec_evaluates_against_eval_spec_member_envelope(tmp_path: Path) -> None:
    engine, store, spec_store, repo, base_sha = _build_engine_fixture(
        tmp_path,
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.HARD,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
    )
    try:
        raw_promo_spec = spec_store.create_spec(
            kind=SpecKind.FEAT,
            slug="release-promo",
            title="Promote weekly into main",
            promote_from="weekly/2026-w52",
            target_branch="main",
            allowed_paths=[],
        )
        # Promotion member envelope restricts writes to app/
        eval_promo_spec = raw_promo_spec.model_copy(update={"allowed_paths": ["app/"]})
        guard = SpecImmutabilityGuard(spec_store, raw_promo_spec)

        findings = [
            _make_finding(fid="f-member-in", file_path="app/core.py", title="In member scope"),
            _make_finding(
                fid="f-member-out",
                file_path="other/helper.py",
                title="Outside member envelope",
            ),
            # Guard-relative spec.md MUST be excluded even though outside eval_spec.allowed_paths
            _make_finding(
                fid="f-spec-md",
                file_path=guard.relative.as_posix(),
                title="Spec contract mention",
            ),
        ]
        run = _create_run(
            store, raw_promo_spec, worktree_path=repo, base_sha=base_sha, run_id="run-promo"
        )
        paused = conv_ops.check_review_autofix_gate(
            engine.runtime,
            spec=raw_promo_spec,
            eval_spec=eval_promo_spec,
            run=run,
            round_num=2,
            blocking=findings,
            counts=[3],
            fingerprints=[{"a", "b", "c"}],
            allow_autofix=True,
            max_autofix_rounds=2,
            handoff_stage=HandoffStage.CONVERGE,
            stop_event=None,
            worktree_path=repo,
            base_sha=base_sha,
            immutability_guard=guard,
        )
        assert paused is not None
        assert "other/helper.py" in paused.status_reason
        assert guard.relative.as_posix() not in paused.status_reason
        _, payload = _latest_needs_human_event(store, run.id)
        assert payload["boundary_anchor_conflicts"] == {
            "unauthorized_protected": [],
            "outside_allowed": ["other/helper.py"],
            "anchor_conflict_finding_ids": ["f-member-out"],
            "truncated": False,
        }
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 7. Bounded Input Work, Item Caps, Serialized Byte Cap & Pre-Storage Secret Redaction
# ---------------------------------------------------------------------------


def test_bounded_input_work_item_caps_and_serialized_byte_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)
    spec = _make_spec(allowed_paths=["app/"])

    seen_lookup_counts: list[int] = []

    def _spy_lookup(
        worktree_path: Path,
        ref: str,
        literal_paths: list[str],
        **kwargs: Any,
    ) -> dict[str, tuple[str | None, str | None]]:
        seen_lookup_counts.append(len(literal_paths))
        return {p: (None, None) for p in literal_paths}

    monkeypatch.setattr("forgecruise.workspace.boundaries._lookup_pinned_blobs_batch", _spy_lookup)

    # Exceed BOTH MAX_ANCHOR_CONFLICT_FINDINGS_SCANNED and MAX_ANCHOR_CONFLICT_CANDIDATE_PATHS
    many_findings = [
        _make_finding(
            fid=f"finding-{idx:04d}",
            file_path=f"other/deep/subpath/module_{idx:04d}_{'x' * 80}.py",
        )
        for idx in range(MAX_ANCHOR_CONFLICT_FINDINGS_SCANNED + 50)
    ]

    report = analyze_review_boundary_anchor_conflicts(
        findings=many_findings,
        eval_spec=spec,
        protected_paths=[".github/"],
        boundary_policy=BoundaryPolicyConfig(allowed_paths_mode=AllowedPathsMode.HARD),
        worktree_path=repo,
        base_sha=base_sha,
    )
    assert report.has_conflicts is True
    assert report.truncated is True
    # Bounded BEFORE Git lookup
    assert seen_lookup_counts == [MAX_ANCHOR_CONFLICT_CANDIDATE_PATHS]
    # Count caps enforced
    assert len(report.outside_allowed) <= MAX_ANCHOR_CONFLICT_ITEMS
    assert len(report.anchor_conflict_finding_ids) <= MAX_ANCHOR_CONFLICT_ITEMS
    # Hard serialized byte budget enforced on default budget
    serialized = json.dumps(report.event_payload, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    assert len(serialized) <= MAX_ANCHOR_CONFLICT_PAYLOAD_BYTES
    assert report.event_payload["boundary_anchor_conflicts"]["truncated"] is True

    # Tight explicit serialized byte budget enforces hard cap on BOTH payload and summary
    tight_budget = 260
    tight_report = analyze_review_boundary_anchor_conflicts(
        findings=many_findings[:20],
        eval_spec=spec,
        protected_paths=[".github/"],
        boundary_policy=BoundaryPolicyConfig(allowed_paths_mode=AllowedPathsMode.HARD),
        worktree_path=repo,
        base_sha=base_sha,
        max_payload_bytes=tight_budget,
    )
    assert tight_report.has_conflicts is True
    assert tight_report.truncated is True
    tight_serialized = json.dumps(
        tight_report.event_payload, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    assert len(tight_serialized) <= tight_budget
    assert len(tight_report.summary.encode("utf-8")) <= tight_budget


def test_pre_storage_secret_redaction_in_sqlite_payload_and_reason(tmp_path: Path) -> None:
    engine, store, spec_store, repo, base_sha = _build_engine_fixture(
        tmp_path,
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.HARD,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
    )
    try:
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="secret-redact",
            title="Secret redaction spec",
            allowed_paths=["app/"],
        )
        guard = SpecImmutabilityGuard(spec_store, spec)
        gh_tok = "ghp_" + "1234567890abcdef1234567890abcd"
        aws_tok = "AKIA" + "1234567890ABCDEF"
        findings = [
            _make_finding(
                fid=f"finding-{aws_tok}",
                file_path=f"other/leak_{gh_tok}.py",
                title="Secret path anchor",
            )
        ]
        run = _create_run(store, spec, worktree_path=repo, base_sha=base_sha, run_id="run-sec")
        paused = conv_ops.check_review_autofix_gate(
            engine.runtime,
            spec=spec,
            eval_spec=spec,
            run=run,
            round_num=2,
            blocking=findings,
            counts=[1],
            fingerprints=[{"s"}],
            allow_autofix=True,
            max_autofix_rounds=2,
            handoff_stage=HandoffStage.CONVERGE,
            stop_event=None,
            worktree_path=repo,
            base_sha=base_sha,
            immutability_guard=guard,
        )
        assert paused is not None
        assert gh_tok not in paused.status_reason
        assert "[REDACTED]" in paused.status_reason

        # Verify raw SQLite payload_json column persisted redacted values (not raw secrets!)
        raw_json = _raw_needs_human_payload_json(tmp_path / "state" / "runtime.db", run.id)
        assert gh_tok not in raw_json
        assert aws_tok not in raw_json
        parsed = json.loads(raw_json)
        diag = parsed["boundary_anchor_conflicts"]
        assert diag["outside_allowed"] == ["other/leak_[REDACTED].py"]
        assert diag["anchor_conflict_finding_ids"] == ["finding-[REDACTED]"]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 8. Strict Verify-Pause Isolation & pause_cb Payload Forwarding
# ---------------------------------------------------------------------------


def test_verify_pauses_are_strictly_isolated_from_review_anchor_enrichment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _DummyRunner(edit_on_autofix=False)
    engine, store, spec_store, repo, base_sha = _build_engine_fixture(
        tmp_path,
        runner=runner,
    )
    try:
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="verify-isolation",
            title="Verify pause isolation spec",
            allowed_paths=["app/"],
        )
        guard = SpecImmutabilityGuard(spec_store, spec)

        def _must_not_run(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("anchor conflict analyzer must NOT run on verify pauses")

        monkeypatch.setattr(conv_ops, "analyze_review_boundary_anchor_conflicts", _must_not_run)

        # 1. Verify budget exhaustion pause (check_verify_autofix_gate)
        run_vb = _create_run(store, spec, worktree_path=repo, base_sha=base_sha, run_id="run-vb")
        cfg = ConvergenceConfig(
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
            max_autofix_rounds=2,
            verify_cmd="pytest -q",
            coding_runner=runner,
            review_runner=runner,
        )
        ok_vb, paused_vb, _ = conv_ops.handle_verify_failure_and_autofix(
            engine.runtime,
            engine.coding_executor,
            spec=spec,
            eval_spec=spec,
            spec_sha=compute_spec_sha(spec),
            run=run_vb,
            worktree_path=repo,
            base_sha=base_sha,
            round_num=2,
            failure_log="FAILED tests/test_existing.py::test_ok",
            verify_cmd="pytest -q",
            zero_change_label="verification failure",
            active_lessons=[],
            immutability_guard=guard,
            cfg=cfg,
        )
        assert ok_vb is False
        assert "Static boundary-anchor diagnostic" not in paused_vb.status_reason
        _, vb_payload = _latest_needs_human_event(store, run_vb.id)
        assert "boundary_anchor_conflicts" not in vb_payload
        assert set(vb_payload.keys()) == {"gate", "suggested_cli", "pause_revision"}

        # 2. Verify zero-diff Auto-Fix stagnation pause
        run_vz = _create_run(store, spec, worktree_path=repo, base_sha=base_sha, run_id="run-vz")
        ok_vz, paused_vz, _ = conv_ops.handle_verify_failure_and_autofix(
            engine.runtime,
            engine.coding_executor,
            spec=spec,
            eval_spec=spec,
            spec_sha=compute_spec_sha(spec),
            run=run_vz,
            worktree_path=repo,
            base_sha=base_sha,
            round_num=0,
            failure_log="FAILED .github/workflows/ci.yml",
            verify_cmd="pytest -q",
            zero_change_label="verification failure",
            active_lessons=[],
            immutability_guard=guard,
            cfg=cfg,
        )
        assert ok_vz is False
        assert "Verify stagnation guard tripped" in paused_vz.status_reason
        assert "Static boundary-anchor diagnostic" not in paused_vz.status_reason
        _, vz_payload = _latest_needs_human_event(store, run_vz.id)
        assert "boundary_anchor_conflicts" not in vz_payload
        assert set(vz_payload.keys()) == {"gate", "suggested_cli", "pause_revision"}
    finally:
        store.close()


def test_runtime_pause_cb_forwards_extra_event_payload(tmp_path: Path) -> None:
    engine, store, spec_store, repo, base_sha = _build_engine_fixture(tmp_path)
    try:
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="pause-cb-fwd",
            title="Pause CB payload forwarding",
            allowed_paths=["app/"],
        )
        run = _create_run(store, spec, worktree_path=repo, base_sha=base_sha, run_id="run-fwd")
        paused = engine.runtime.pause_cb(
            spec,
            run,
            "Custom pause reason",
            handoff_stage=HandoffStage.CONVERGE,
            extra_event_payload={"custom_key": {"nested": True}},
        )
        assert paused.phase == RunPhase.NEEDS_HUMAN
        assert paused.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        _, payload = _latest_needs_human_event(store, run.id)
        assert payload["custom_key"] == {"nested": True}
        assert payload["gate"] == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED.value
    finally:
        store.close()
