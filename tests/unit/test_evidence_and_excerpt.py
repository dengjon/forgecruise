"""Unit tests for smart_excerpt, failure highlights, diff numstat, and EvidenceBrief (WP-1)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from forgecruise.harness.evidence import (
    build_evidence_brief,
    classify_path_layer,
    enrich_diff_stats,
    extract_failure_highlights,
    parse_unified_diff_stats,
    smart_excerpt,
)
from forgecruise.models import (
    FileDiffStat,
    FindingDisposition,
    FindingSeverity,
    NeedsHumanGate,
    ReviewFinding,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecKind,
    SpecStatus,
    StepKind,
    StepStatus,
    TimelineStep,
)
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox


def _make_spec() -> SpecContract:
    return SpecContract(
        id="FEAT-101",
        slug="evidence-brief",
        title="Surface deterministic evidence brief for human review",
        kind=SpecKind.FEAT,
        status=SpecStatus.READY,
        target_branch="main",
        allowed_paths=["forgecruise/"],
        authorized_protected_paths=["tests/unit/test_evidence.py"],
        body_markdown=(
            "## Goal\n"
            "Ensure reviewers see deterministic verification outcomes and risk audits.\n\n"
            "## Acceptance Criteria\n"
            "- [ ] Preserve tail failure lines in excerpts.\n"
            "- [x] Never silence downgraded blocking security findings.\n"
        ),
    )


def _make_run(**overrides: object) -> RunRecord:
    base = RunRecord(
        id="run-001",
        spec_id="FEAT-101",
        phase=RunPhase.NEEDS_HUMAN,
        branch_name="fc/feat-101",
        target_branch="main",
        needs_human_gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
        changed_files=["forgecruise/engine.py", "tests/unit/test_evidence.py"],
    )
    return base.model_copy(update=overrides)


def test_smart_excerpt_preserves_head_and_tail_failure_details() -> None:
    prefix = "SETUP: starting pytest run\n" + ("noise line\n" * 200)
    tail_error = "FAILED tests/unit/test_core.py::test_invariant - AssertionError: expected 1 == 2"
    raw = prefix + tail_error

    excerpt = smart_excerpt(raw, head_chars=120, tail_chars=240)
    assert "SETUP: starting pytest run" in excerpt
    assert "AssertionError: expected 1 == 2" in excerpt
    assert "omitted" in excerpt
    assert len(excerpt) < len(raw)


def test_extract_failure_highlights_focuses_on_tail_errors() -> None:
    lines = [
        "collecting ... collected 50 items",
        *[f"FAILED tests/test_{i}.py::test_case - AssertionError: boom {i}" for i in range(12)],
        "ERROR collecting tests/test_broken.py",
    ]
    highlights = extract_failure_highlights("\n".join(lines), max_items=4)
    assert len(highlights) == 4
    assert highlights[-1] == "ERROR collecting tests/test_broken.py"
    assert "boom 11" in highlights[-2]


def test_parse_unified_diff_stats_and_layer_classification() -> None:
    diff_text = (
        "diff --git a/forgecruise/engine.py b/forgecruise/engine.py\n"
        "--- a/forgecruise/engine.py\n"
        "+++ b/forgecruise/engine.py\n"
        "@@ -1,2 +1,3 @@\n"
        "-old_line()\n"
        "+new_line_1()\n"
        "+new_line_2()\n"
        "diff --git a/tests/unit/test_evidence.py b/tests/unit/test_evidence.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/tests/unit/test_evidence.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def test_ok():\n"
        "+    assert True\n"
    )
    parsed = parse_unified_diff_stats(diff_text)
    assert len(parsed) == 2
    assert parsed[0].path == "forgecruise/engine.py"
    assert parsed[0].additions == 2
    assert parsed[0].deletions == 1
    assert parsed[0].status == "modified"
    assert parsed[0].layer == "engine"
    assert parsed[1].status == "added"
    assert parsed[1].layer == "tests"
    assert classify_path_layer("web/src/views/RunsView.tsx") == "web"

    enriched = enrich_diff_stats(
        parsed,
        protected_paths=["tests/"],
        allowed_paths=["forgecruise/"],
        authorized_protected_paths=["tests/unit/test_evidence.py"],
    )
    by_path = {item.path: item for item in enriched}
    assert by_path["tests/unit/test_evidence.py"].is_protected is True
    assert by_path["tests/unit/test_evidence.py"].outside_allowed is False
    assert by_path["forgecruise/engine.py"].is_protected is False
    assert by_path["forgecruise/engine.py"].outside_allowed is False


def test_build_evidence_brief_surfaces_downgraded_blockers_and_inconclusive_poc() -> None:
    spec = _make_spec()
    run = _make_run()
    steps = [
        TimelineStep(
            id="step-1",
            run_id=run.id,
            round_num=0,
            kind=StepKind.PATH_CHECK,
            status=StepStatus.PASSED,
            summary="Path boundary check clean (2 file(s))",
        ),
        TimelineStep(
            id="step-2",
            run_id=run.id,
            round_num=0,
            kind=StepKind.VERIFY,
            status=StepStatus.PASSED,
            summary="Verification passed (exit=0)",
        ),
    ]
    findings = [
        ReviewFinding(
            id="f-sec",
            run_id=run.id,
            round_num=0,
            severity=FindingSeverity.MINOR,
            original_severity=FindingSeverity.BLOCKER,
            category="security",
            file_path="forgecruise/engine.py",
            title="Potential token leak in subprocess env",
            detail="Env might leak token",
            disposition=FindingDisposition.REFUTED_BY_VERIFIER,
            disposition_reason="Verifier noted build_sanitized_env strips tokens",
        ),
        ReviewFinding(
            id="f-poc",
            run_id=run.id,
            round_num=0,
            severity=FindingSeverity.MAJOR,
            original_severity=FindingSeverity.MAJOR,
            category="boundary",
            file_path="forgecruise/engine.py",
            title="Race on concurrent branch push",
            detail="Concurrent update could collide",
            disposition=FindingDisposition.ACTIVE,
            poc_status="inconclusive",
            disposition_reason="PoC harness timed out before reproducing",
        ),
    ]
    diff_stats = [
        FileDiffStat(path="forgecruise/engine.py", additions=24, deletions=5, layer="engine"),
        FileDiffStat(
            path="tests/unit/test_evidence.py",
            additions=40,
            deletions=0,
            status="added",
            layer="tests",
            is_protected=True,
        ),
    ]

    brief = build_evidence_brief(
        spec=spec,
        run=run,
        steps=steps,
        findings=findings,
        diff_stats=diff_stats,
        protected_paths=["tests/"],
    )

    assert brief.spec_id == "FEAT-101"
    assert brief.spec_title == spec.title
    assert len(brief.acceptance_criteria) == 2
    assert brief.path_boundary_passed is True
    assert brief.verify_passed is True
    assert brief.verify_exit_code == 0
    assert brief.downgraded_blocking_count == 1
    assert brief.inconclusive_poc_count == 1
    assert brief.blocking_findings_count == 1
    assert brief.total_additions == 64
    assert brief.total_deletions == 5
    assert brief.risk_level == "high"
    audit_kinds = {item.kind for item in brief.risk_audit_items}
    assert {"downgraded_blocker", "inconclusive_poc", "protected_path_touched"} <= audit_kinds


def test_store_persists_and_migrates_run_evidence(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime.db"
    store = RuntimeStore(db_path)
    run = _make_run()
    store.create_run(run)

    stats = [FileDiffStat(path="forgecruise/engine.py", additions=12, deletions=3, layer="engine")]
    brief = build_evidence_brief(
        spec=_make_spec(),
        run=run,
        steps=[],
        findings=[],
        diff_stats=stats,
        protected_paths=["tests/"],
    )
    store.save_run_evidence(run.id, diff_stats=stats, evidence_brief=brief)
    store.close()

    reopened = RuntimeStore(db_path)
    detail = reopened.get_run_detail(run.id)
    reopened.close()
    assert detail is not None
    assert len(detail.diff_stats) == 1
    assert detail.diff_stats[0].additions == 12
    assert detail.evidence_brief is not None
    assert detail.evidence_brief.spec_id == "FEAT-101"
    assert detail.evidence_brief.total_additions == 12


def test_workspace_get_diff_numstat_includes_tracked_and_untracked(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    (repo / "app.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()

    (repo / "app.py").write_text("a = 1\nb = 3\nc = 4\n", encoding="utf-8")
    (repo / "extra.py").write_text("x = 1\ny = 2\n", encoding="utf-8")

    sandbox = GitWorktreeSandbox(repo_root=repo, protected_paths=["tests/"])
    stats = sandbox.get_diff_numstat(repo, base_sha)
    by_path = {item.path: item for item in stats}
    assert by_path["app.py"].additions == 2
    assert by_path["app.py"].deletions == 1
    assert by_path["app.py"].status == "modified"
    assert by_path["extra.py"].additions == 2
    assert by_path["extra.py"].status == "added"


def test_render_evidence_brief_markdown_and_pr_body_preserve_risks_and_metadata() -> None:
    from forgecruise.engine import WorkflowEngine
    from forgecruise.harness.evidence import render_evidence_brief_markdown
    from forgecruise.models import PullRequestMetadata, parse_pr_metadata_comment

    spec = _make_spec()
    run = _make_run()
    findings = [
        ReviewFinding(
            id="f-down",
            run_id=run.id,
            round_num=0,
            severity=FindingSeverity.MINOR,
            original_severity=FindingSeverity.BLOCKER,
            category="security",
            file_path="forgecruise/engine.py",
            title="Refuted injection risk",
            detail="Checked",
            disposition=FindingDisposition.REFUTED_BY_VERIFIER,
            disposition_reason="Parameterized query verified",
        )
    ]
    stats = [
        FileDiffStat(
            path="forgecruise/engine.py",
            additions=18,
            deletions=4,
            status="modified",
            layer="engine",
        )
    ]
    brief = build_evidence_brief(
        spec=spec,
        run=run,
        steps=[],
        findings=findings,
        diff_stats=stats,
        protected_paths=["tests/"],
    )
    md = render_evidence_brief_markdown(brief, stats)
    assert "### Intent & Acceptance Criteria" in md
    assert "### Control-Plane Verification Truth" in md
    assert "### Risk & Downgrade Audit" in md
    assert "downgraded_blocker" in md
    assert "Refuted injection risk" in md
    assert "### Changed Files by Layer (1)" in md

    meta = PullRequestMetadata(spec_id=spec.id, spec_sha="abc123")
    pr_body = WorkflowEngine._render_pr_body(spec, meta, brief=brief, diff_stats=stats)
    assert "### Risk & Downgrade Audit" in pr_body
    parsed = parse_pr_metadata_comment(pr_body)
    assert parsed is not None
    assert parsed.spec_id == spec.id
