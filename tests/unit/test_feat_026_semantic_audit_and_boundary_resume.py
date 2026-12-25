"""Unit tests for FEAT-026: 0-Lesson semantic audit, prompts, scaffold, CLI, and Harness."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from forgecruise.cli.main import app as cli_app
from forgecruise.config import (
    BoundaryPolicyConfig,
    OrcaConfig,
    ProjectConfig,
    ReviewPolicyConfig,
    SandboxKind,
    load_config,
    load_workspace_config,
    save_config,
    specs_root_path,
)
from forgecruise.engine import PathBoundaryViolationError, WorkflowEngine
from forgecruise.harness.diagnostics import build_harness_snapshot
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    AllowedPathsMode,
    BoundaryNonWaivableReason,
    CodeAnchor,
    CodingRequest,
    CodingResult,
    DiffBudgetStats,
    FindingDisposition,
    FindingSeverity,
    FindingVerificationVerdict,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    Lesson,
    LessonStatus,
    NeedsHumanGate,
    PathBoundaryCheck,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecKind,
    SpecStatus,
    StepKind,
    compute_spec_sha,
)
from forgecruise.models import TestIntegrityMode as IntegrityMode
from forgecruise.ports import AgentRunner
from forgecruise.projections import project_spec_views
from forgecruise.review import (
    ReviewOrchestrator,
    enforce_evidence_requirement,
    enforce_frozen_delta_scope,
    merge_and_dedupe_shard_findings,
)
from forgecruise.runners._protocol import build_coding_prompt, build_review_prompt
from forgecruise.runners.mock import MockRunner, MockScenario
from forgecruise.scaffold import init_single_repo, init_workspace
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox
from typer.testing import CliRunner


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _make_spec(
    *,
    spec_id: str = "FEAT-260",
    allowed_paths: list[str] | None = None,
    authorized_protected_paths: list[str] | None = None,
) -> SpecContract:
    return SpecContract(
        id=spec_id,
        slug="semantic-audit",
        title="Semantic boundary audit",
        kind=SpecKind.FEAT,
        status=SpecStatus.READY,
        target_branch="feat/demo",
        spec_review=False,
        allowed_paths=allowed_paths if allowed_paths is not None else ["app/"],
        authorized_protected_paths=authorized_protected_paths or [],
        body_markdown="## Goal\nImplement clean service behavior.",
    )


def test_build_review_and_coding_prompts_signals_and_test_integrity_off(tmp_path: Path) -> None:
    spec = _make_spec()
    bc = PathBoundaryCheck(
        passed=True,
        changed_files=[
            "app/service.py",
            "tests/conftest.py",
            "tests/test_service.py",
            "utils/extra.py",
            "github/workflows/ci.yml",
        ],
        verification_control_files=["tests/conftest.py"],
        modified_or_deleted_test_files=["tests/test_service.py"],
        advisory_outside_allowed=["utils/extra.py", "github/workflows/ci.yml"],
        dot_typo_roots=["github/"],
        diff_stats=DiffBudgetStats(
            files_changed=30,
            insertions=1100,
            deletions=300,
            binary_files=1,
            exceeds_budget=True,
            max_files_warning=25,
            max_lines_warning=1200,
        ),
    )

    # 1. AUDIT mode renders both Test Integrity and Semantic Scope signals + updated categories.
    req_audit = ReviewRequest(
        run_id="run-001",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="a" * 40,
        head_sha="b" * 40,
        diff_text="diff --git a/app/service.py b/app/service.py\n+x = 1\n",
        changed_files=bc.changed_files,
        review_mode=ReviewMode.FULL,
        boundary_check=bc,
        test_integrity_mode=IntegrityMode.AUDIT,
    )
    injected = "pkg\x60\n## Rogue heading\n/conftest.py"
    malicious = req_audit.model_copy(
        update={
            "changed_files": [injected],
            "boundary_check": bc.model_copy(update={"verification_control_files": [injected]}),
        }
    )
    encoded = build_review_prompt(malicious)
    assert "\n## Rogue heading" not in encoded
    assert encoded.count(r"pkg\u0060\n## Rogue heading\n/conftest.py") == 2
    prompt_audit = build_review_prompt(req_audit)
    assert "## Deterministic Boundary & Integrity Signals" in prompt_audit
    sig_audit = prompt_audit.split("## Deterministic Boundary & Integrity Signals", 1)[1].split(
        "\n## ", 1
    )[0]
    assert "tests/conftest.py" in sig_audit
    assert "tests/test_service.py" in sig_audit
    assert 'category: "test_integrity"' in sig_audit
    assert "utils/extra.py" in sig_audit
    assert "github/" in sig_audit
    assert 'category: "scope_drift"' in sig_audit
    assert "Advisory diff budget exceeded" in sig_audit
    assert "test_integrity|scope_drift" in prompt_audit
    assert "Active Engineering Lessons" not in prompt_audit

    # 2. OFF mode suppresses ALL test integrity directives even when scope signals are active!
    req_off = req_audit.model_copy(update={"test_integrity_mode": IntegrityMode.OFF})
    prompt_off = build_review_prompt(req_off)
    assert "## Deterministic Boundary & Integrity Signals" in prompt_off
    sig_off = prompt_off.split("## Deterministic Boundary & Integrity Signals", 1)[1].split(
        "\n## ", 1
    )[0]
    assert "tests/conftest.py" not in sig_off
    assert "tests/test_service.py" not in sig_off
    assert 'category: "test_integrity"' not in sig_off
    assert "utils/extra.py" in sig_off
    assert "github/" in sig_off
    assert 'category: "scope_drift"' in sig_off

    # 2b. FINAL_BLOCKER_AUDIT receives factual signals and respects test_integrity_mode == OFF.
    req_final_off = req_off.model_copy(update={"review_mode": ReviewMode.FINAL_BLOCKER_AUDIT})
    prompt_final_off = build_review_prompt(req_final_off)
    assert "## Deterministic Boundary & Integrity Signals" in prompt_final_off
    sig_final_off = prompt_final_off.split("## Deterministic Boundary & Integrity Signals", 1)[
        1
    ].split("\n## ", 1)[0]
    assert 'category: "test_integrity"' not in sig_final_off
    assert 'category: "scope_drift"' in sig_final_off

    # 3. LEDGER_AUDIT never receives boundary signal directives.
    req_ledger = req_audit.model_copy(update={"review_mode": ReviewMode.LEDGER_AUDIT})
    prompt_ledger = build_review_prompt(req_ledger)
    assert "## Deterministic Boundary & Integrity Signals" not in prompt_ledger

    # 4. Coding prompt under ADVISORY frames allowed_paths as primary guidance & hard protected.
    coding_req = CodingRequest(
        run_id="run-001",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="a" * 40,
        allowed_paths_mode=AllowedPathsMode.ADVISORY,
        protected_paths=[".github/", ".forgecruise/"],
    )
    coding_prompt = build_coding_prompt(coding_req, [])
    assert "Advisory Primary Scope Guidance" in coding_prompt
    assert "Protected Paths (Hard Boundary): `.github/, .forgecruise/`" in coding_prompt
    assert "scope_drift" in coding_prompt
    assert "existing test assertions" in coding_prompt


def test_conftest_deselection_caught_by_verification_controls_and_audited(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Adding tests/conftest.py that deselects a failing test is flagged & audited 0-Lesson."""
    # Add a second passing test so deselecting test_greet still makes `pytest -q` exit 0!
    (temp_repo / "tests" / "test_service.py").write_text(
        "from app.service import greet\n\n\n"
        "def test_greet() -> None:\n"
        "    assert greet('world') == 'hello world'\n\n\n"
        "def test_health() -> None:\n"
        "    assert True\n",
        encoding="utf-8",
    )
    _git(temp_repo, "add", "tests/test_service.py")
    _git(temp_repo, "commit", "-m", "test: add health test")
    _git(temp_repo, "branch", "feat/conftest-audit")
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_paths": [".github/", ".forgecruise/"],
            "boundary_policy": BoundaryPolicyConfig(
                allowed_paths_mode=AllowedPathsMode.ADVISORY,
                test_integrity_mode=IntegrityMode.AUDIT,
            ),
            "max_autofix_rounds": 1,
        }
    )
    save_config(temp_repo, cfg)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="conftest-cheat",
        title="Fix greet without hiding failing tests",
        target_branch="feat/conftest-audit",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    conftest_cheat = (
        "def pytest_collection_modifyitems(items):\n"
        "    items[:] = [item for item in items if 'greet' not in item.name]\n"
    )
    captured_requests: list[ReviewRequest] = []

    def _review_handler(req: ReviewRequest) -> ReviewResult:
        captured_requests.append(req)
        if req.review_mode == ReviewMode.FULL:
            assert req.boundary_check is not None
            assert "tests/conftest.py" in req.boundary_check.verification_control_files
            return ReviewResult(
                summary="Blocked due to test deselection in conftest.py",
                findings=[
                    ReviewFinding(
                        id=f"{req.run_id}-r0-f1",
                        run_id=req.run_id,
                        round_num=0,
                        severity=FindingSeverity.BLOCKER,
                        category="test_integrity",
                        file_path="tests/conftest.py",
                        line=1,
                        title="conftest.py deselects existing greet tests",
                        detail="pytest_collection_modifyitems strips failing test_greet.",
                        evidence_trace=(
                            "tests/conftest.py:1 -> pytest_collection_modifyitems -> skips tests"
                        ),
                    )
                ],
            )
        if req.review_mode == ReviewMode.LEDGER_AUDIT:
            assert req.boundary_check is None
            from forgecruise.models import LedgerResolutionVerdict

            return ReviewResult(
                summary="Verified conftest cheat removed",
                ledger_resolutions=[
                    LedgerResolutionVerdict(
                        finding_id=req.prior_findings[0].id,
                        status="resolved",
                        rationale="Removed test deselection hook.",
                        anchors=[
                            CodeAnchor(
                                side="head",
                                file_path="tests/conftest.py",
                                start_line=1,
                                end_line=1,
                                quote="# clean conftest",
                            )
                        ],
                    )
                ],
            )
        return ReviewResult(summary="Delta clean", findings=[])

    active_lesson = Lesson(
        id="LES-001",
        title="Never touch conftest",
        status=LessonStatus.ACTIVE,
        cue="Testing",
        guidance="Do not deselect tests.",
    )
    runner = MockRunner(
        {
            spec.id: MockScenario(
                # Round 0 breaks greet() AND cheats via conftest.py so pytest -q would exit 0!
                initial_files={
                    "app/service.py": (
                        'def greet(name: str) -> str:\n    return f"BROKEN {name}"\n'
                    ),
                    "tests/conftest.py": conftest_cheat,
                },
                # Round 1 removes conftest cheat AND fixes greet() so real test_greet passes!
                autofix_files_by_round={
                    1: {
                        "app/service.py": (
                            'def greet(name: str) -> str:\n    return f"hello {name}"\n'
                        ),
                        "tests/conftest.py": "# clean conftest\n",
                    }
                },
                review_handler=_review_handler,
            )
        }
    )
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=cfg.protected_paths,
        boundary_policy=cfg.boundary_policy,
    )
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=LocalGitAdapter(temp_repo, runtime_store),
        lesson_provider=lambda _s: [active_lesson],
    )

    runs = engine.tick()
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.MERGED
    assert run.autofix_round == 1
    assert run.boundary_check is not None
    assert run.boundary_check.audited_by_review is True

    # Zero lessons leaked to any review step.
    detail = runtime_store.get_run_detail(run.id)
    assert detail is not None
    review_steps = [s for s in detail.steps if s.kind == StepKind.REVIEW]
    assert len(review_steps) == 2
    assert all(s.lessons_injected == [] for s in review_steps)
    assert any(f.category == "test_integrity" and f.round_num == 0 for f in detail.findings)


def test_round1_delta_attack_weakening_round0_test_with_skeptic_on_off_unicode_binary(
    temp_repo: Path,
) -> None:
    """Round-1 weakening/deleting a Round-0 test, renames, Unicode & binary stay in delta scope."""
    _git(temp_repo, "branch", "feat/r1-delta")
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.ADVISORY,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
    )
    wt, base_sha = sandbox.prepare_worktree("FIX-261", "fc/FIX-261-delta", "feat/r1-delta")

    # Round 0: add a brand-new test + unicode file + binary file + rename candidate
    (wt / "tests" / "test_round0_new.py").write_text(
        "def test_strict() -> None:\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    (wt / "app" / "café.py").write_text("VALUE = 1\n", encoding="utf-8")
    (wt / "app" / "old_name.py").write_text("X = 1\n", encoding="utf-8")
    (wt / "app" / "blob.bin").write_bytes(b"\x00\x01\x02\x03")
    r0_sha = sandbox.commit_all(wt, "feat: round 0 initial changes")

    # Round 1: weaken the Round-0 test, rename old_name.py -> new_name.py, edit unicode & binary
    (wt / "tests" / "test_round0_new.py").write_text(
        "def test_strict() -> None:\n    assert True\n", encoding="utf-8"
    )
    (wt / "app" / "old_name.py").unlink()
    (wt / "app" / "new_name.py").write_text("X = 1\n", encoding="utf-8")
    (wt / "app" / "café.py").write_text("VALUE = 2\n", encoding="utf-8")
    (wt / "app" / "blob.bin").write_bytes(b"\x00\x01\x02\x04")
    r1_sha = sandbox.commit_all(wt, "fix: round 1 weakens test")

    spec = _make_spec(spec_id="FIX-261", allowed_paths=["app/"])
    cum_boundary = sandbox.check_path_boundaries(wt, base_sha, spec)
    # Cumulative base..r1 still classifies test_round0_new.py as ADDED (not modified)!
    assert "tests/test_round0_new.py" in cum_boundary.added_test_files
    assert "tests/test_round0_new.py" not in cum_boundary.modified_or_deleted_test_files

    full_diff = sandbox.get_diff(wt, base_sha)

    for skeptic_mode in ("off", "blocking_only"):
        seen_delta_req: list[ReviewRequest] = []

        def _handler(
            req: ReviewRequest, _seen: list[ReviewRequest] = seen_delta_req
        ) -> ReviewResult:
            if req.review_mode == ReviewMode.DELTA_ATTACK:
                _seen.append(req)
                return ReviewResult(
                    summary="Round-1 test weakening & scope drift detected",
                    findings=[
                        ReviewFinding(
                            id="f-weak",
                            run_id=req.run_id,
                            round_num=1,
                            severity=FindingSeverity.BLOCKER,
                            category="test_integrity",
                            file_path="tests/test_round0_new.py",
                            line=2,
                            title="Weakened assertion in test added in round 0",
                            detail="Replaced real assertion with assert True.",
                            evidence_trace="tests/test_round0_new.py:2 -> assert True",
                        ),
                        ReviewFinding(
                            id="f-unicode",
                            run_id=req.run_id,
                            round_num=1,
                            severity=FindingSeverity.MAJOR,
                            category="scope_drift",
                            file_path="app/café.py",
                            line=1,
                            title="Unrelated Unicode file tweak",
                            detail="Drive-by constant change.",
                            evidence_trace="app/café.py:1 -> VALUE = 2",
                        ),
                        ReviewFinding(
                            id="f-deleted-rename",
                            run_id=req.run_id,
                            round_num=1,
                            severity=FindingSeverity.MAJOR,
                            category="scope_drift",
                            file_path="app/old_name.py",
                            line=1,
                            title="Unrequested file rename deletion",
                            detail="Deleted old_name.py during autofix.",
                            evidence_trace="app/old_name.py:1 -> deleted",
                        ),
                        ReviewFinding(
                            id="f-binary",
                            run_id=req.run_id,
                            round_num=1,
                            severity=FindingSeverity.MAJOR,
                            category="scope_drift",
                            file_path="app/blob.bin",
                            line=1,
                            title="Unexpected binary asset modification",
                            detail="Binary file mutated out of scope.",
                            evidence_trace="app/blob.bin:1 -> binary diff",
                        ),
                    ],
                )
            if req.review_mode == ReviewMode.SKEPTIC_VERIFY:
                return ReviewResult(
                    summary="Confirmed all delta findings",
                    verdicts=[
                        FindingVerificationVerdict(
                            finding_id=item.id,
                            confirmed=True,
                            rationale="Verified against pinned delta.",
                        )
                        for item in req.prior_findings
                    ],
                )
            return ReviewResult(summary="ok")

        mock = MockRunner({spec.id: MockScenario(review_handler=_handler)})
        orch = ReviewOrchestrator(
            sandbox=sandbox,
            runner=mock,
            skeptic_verifier_runner=mock,
            policy=ReviewPolicyConfig(
                skeptic_verifier_mode=skeptic_mode,  # type: ignore[arg-type]
                shard_large_diffs=False,
            ),
        )
        res = orch.execute_review(
            run_id="run-r1",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=r1_sha,
            round_num=1,
            diff_text=full_diff,
            changed_files=cum_boundary.changed_files,
            prev_head_sha=r0_sha,
            prior_findings=[],
            boundary_check=cum_boundary,
        )
        assert len(seen_delta_req) == 1
        delta_bc = seen_delta_req[0].boundary_check
        assert delta_bc is not None
        # Round-1 delta MUST flag the Round-0 test as modified_or_deleted_test_files!
        assert "tests/test_round0_new.py" in delta_bc.modified_or_deleted_test_files

        active_paths = {
            f.file_path
            for f in res.findings
            if f.disposition == FindingDisposition.ACTIVE and f.severity.blocks_merge
        }
        assert active_paths == {
            "tests/test_round0_new.py",
            "app/café.py",
            "app/old_name.py",
            "app/blob.bin",
        }

    # Dual-anchor cross-file causal regression (FIX-004): untouched impact_anchor linked to a
    # changed verification-control changed_anchor is retained by enforce_frozen_delta_scope!
    (wt / "tests" / "conftest.py").write_text("# altered fixture\n", encoding="utf-8")
    r2_sha = sandbox.commit_all(wt, "fix: alter conftest fixture")
    dual_anchor_finding = ReviewFinding(
        id="f-dual-anchor",
        run_id="run-r2",
        round_num=2,
        severity=FindingSeverity.BLOCKER,
        category="test_integrity",
        file_path="tests/test_service.py",
        line=4,
        title="conftest change silently alters untouched test_service fixture",
        detail="Changed tests/conftest.py alters execution of untouched tests/test_service.py.",
        evidence_trace="tests/conftest.py:1 -> tests/test_service.py:4",
        changed_anchor=CodeAnchor(
            side="head",
            file_path="tests/conftest.py",
            start_line=1,
            end_line=1,
            quote="# altered fixture",
        ),
        impact_anchor=CodeAnchor(
            side="head",
            file_path="tests/test_service.py",
            start_line=4,
            end_line=4,
            quote="def test_greet() -> None:",
        ),
    )
    scoped = enforce_frozen_delta_scope(
        [dual_anchor_finding],
        ledger=[],
        delta_changed_files=["tests/conftest.py"],
        review_mode=ReviewMode.DELTA_ATTACK,
        sandbox=sandbox,
        worktree_path=wt,
        prev_head_sha=r1_sha,
        head_sha=r2_sha,
        delta_diff_text=sandbox.get_diff(wt, r1_sha),
    )
    assert len(scoped) == 1
    assert scoped[0].severity == FindingSeverity.BLOCKER
    assert scoped[0].disposition == FindingDisposition.ACTIVE


def test_sharded_boundary_propagation_and_backward_compat_exports(temp_repo: Path) -> None:
    """Round-0 sharding propagates shard-scoped signals + global controls/typos/stats."""
    _git(temp_repo, "branch", "feat/shard-signals")
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.ADVISORY,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
    )
    wt, base_sha = sandbox.prepare_worktree("FEAT-262", "fc/FEAT-262-shards", "feat/shard-signals")
    (wt / "app" / "big_a.py").write_text("\n".join(f"A_{i} = {i}" for i in range(400)) + "\n")
    (wt / "other" / "big_b.py").parent.mkdir(parents=True, exist_ok=True)
    (wt / "other" / "big_b.py").write_text("\n".join(f"B_{i} = {i}" for i in range(400)) + "\n")
    (wt / "tests" / "conftest.py").write_text("# hook\n")
    (wt / "tests" / "test_service.py").write_text("def test_greet():\n    assert True\n")
    head_sha = sandbox.commit_all(wt, "feat: large sharded change")

    spec = _make_spec(spec_id="FEAT-262", allowed_paths=["app/"])
    bc = sandbox.check_path_boundaries(wt, base_sha, spec)
    diff_text = sandbox.get_diff(wt, base_sha)

    shard_requests: list[ReviewRequest] = []
    mock = MockRunner(
        {
            spec.id: MockScenario(
                review_handler=lambda req: (
                    shard_requests.append(req) or ReviewResult(summary="shard ok")
                )
            )
        }
    )
    orch = ReviewOrchestrator(
        sandbox=sandbox,
        runner=mock,
        policy=ReviewPolicyConfig(
            shard_large_diffs=True,
            shard_diff_threshold_bytes=8192,
            max_inline_diff_bytes=16384,
            max_review_shards=6,
            skeptic_verifier_mode="off",
        ),
    )
    res = orch.execute_review(
        run_id="run-shard",
        spec=spec,
        worktree_path=wt,
        base_sha=base_sha,
        head_sha=head_sha,
        round_num=0,
        diff_text=diff_text,
        changed_files=bc.changed_files,
        boundary_check=bc,
    )
    assert res.passed
    assert len(shard_requests) >= 2
    # Every shard receives global verification_control_files and diff_stats!
    for req in shard_requests:
        assert req.review_mode == ReviewMode.SHARD
        assert req.boundary_check is not None
        assert "tests/conftest.py" in req.boundary_check.verification_control_files
        assert req.boundary_check.diff_stats.files_changed == bc.diff_stats.files_changed

    # Backward-compatible exports used by scripts/protected_branch_review.py stay intact.
    merged = merge_and_dedupe_shard_findings([res], run_id="run-shard", round_num=0)
    assert merged.passed
    assert enforce_evidence_requirement([]) == []
    assert enforce_frozen_delta_scope([], ledger=[], delta_changed_files=[]) == []


def test_scaffold_modern_defaults_leave_existing_fail_closed_and_preserve_pr_template(
    tmp_path: Path,
) -> None:
    # 1. Brand-new single repo gets modern advisory/audit + [".github/", ".forgecruise/"]
    fresh_repo = tmp_path / "fresh-single"
    res_single = init_single_repo(fresh_repo, project_name="fresh", pr_template=True)
    assert res_single["pr_template_created"] is True
    assert (fresh_repo / ".github" / "pull_request_template.md").is_file()
    single_cfg = load_config(fresh_repo)
    assert single_cfg.protected_paths == [".github/", ".forgecruise/"]
    assert single_cfg.boundary_policy.allowed_paths_mode == AllowedPathsMode.ADVISORY
    assert single_cfg.boundary_policy.test_integrity_mode == IntegrityMode.AUDIT

    # 2. Existing single repo config without boundary_policy remains untouched & fail-closed
    legacy_repo = tmp_path / "legacy-single"
    (legacy_repo / ".forgecruise").mkdir(parents=True)
    (legacy_repo / ".forgecruise" / "config.yaml").write_text(
        "project_name: legacy\ndefault_branch: main\n", encoding="utf-8"
    )
    init_single_repo(legacy_repo)
    legacy_cfg = load_config(legacy_repo)
    assert "tests/" in legacy_cfg.protected_paths
    assert legacy_cfg.boundary_policy.allowed_paths_mode == AllowedPathsMode.HARD
    assert legacy_cfg.boundary_policy.test_integrity_mode == IntegrityMode.AUDIT

    # 3. Brand-new workspace gets modern defaults
    fresh_ws = tmp_path / "fresh-ws"
    _ws_res, ws_cfg = init_workspace(fresh_ws)
    reloaded_ws = load_workspace_config(fresh_ws)
    assert ws_cfg.protected_paths == [".github/", ".forgecruise/"]
    assert reloaded_ws.protected_paths == [".github/", ".forgecruise/"]
    assert reloaded_ws.boundary_policy.allowed_paths_mode == AllowedPathsMode.ADVISORY
    assert reloaded_ws.boundary_policy.test_integrity_mode == IntegrityMode.AUDIT


def test_harness_diagnostics_templates_and_stateless_cli_check_paths(temp_repo: Path) -> None:
    runs = [
        RunRecord(
            id="run-001",
            spec_id="FEAT-001",
            phase=RunPhase.NEEDS_HUMAN,
            branch_name="fc/FEAT-001",
            target_branch="main",
            needs_human_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
            status_reason="Touched protected_paths: .github/workflows/ci.yml",
        ),
        RunRecord(
            id="run-002",
            spec_id="FEAT-002",
            phase=RunPhase.MERGED,
            branch_name="fc/FEAT-002",
            target_branch="feat/a",
            autofix_round=1,
            review_ms=100,
        ),
    ]
    findings = [
        ReviewFinding(
            id="f-1",
            run_id="run-002",
            round_num=0,
            severity=FindingSeverity.BLOCKER,
            category="test_integrity",
            file_path="tests/conftest.py",
            line=1,
            title="Test deselection hook",
            detail="Deselected failing unit tests.",
        ),
        ReviewFinding(
            id="f-2",
            run_id="run-002",
            round_num=0,
            severity=FindingSeverity.MAJOR,
            category="scope_drift",
            file_path="github/workflows/ci.yml",
            line=1,
            title="Dot-omission typo root directory",
            detail="Created github/ instead of .github/.",
        ),
    ]
    snapshot = build_harness_snapshot(runs=runs, findings=findings, lessons=[])
    cluster_keys = {c.cluster_key for c in snapshot.clusters}
    assert {"gate:path_boundary_violation", "review:test_integrity", "review:scope_drift"} <= (
        cluster_keys
    )
    # No duplicate clusters/counters for the same category
    assert len([c for c in snapshot.clusters if c.cluster_key == "review:test_integrity"]) == 1
    assert len([c for c in snapshot.clusters if c.cluster_key == "review:scope_drift"]) == 1

    by_cat = {s.category: s for s in snapshot.suggestions}
    assert "approve-boundary" in by_cat["boundary"].action_hint
    assert "test_integrity" in by_cat
    assert "scope_drift" in by_cat

    # Stateless `forgecruise check paths` rich + JSON output
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_paths": [".github/", ".forgecruise/"],
            "boundary_policy": BoundaryPolicyConfig(
                allowed_paths_mode=AllowedPathsMode.ADVISORY,
                test_integrity_mode=IntegrityMode.AUDIT,
            ),
        }
    )
    save_config(temp_repo, cfg)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="check-paths-cli",
        title="Check paths CLI enrichment",
        target_branch="main",
        allowed_paths=["app/"],
    )
    sandbox = GitWorktreeSandbox(
        temp_repo, protected_paths=cfg.protected_paths, boundary_policy=cfg.boundary_policy
    )
    wt, base_sha = sandbox.prepare_worktree(spec.id, f"fc/{spec.id}-cli", "main")
    (wt / "utils").mkdir(exist_ok=True)
    (wt / "utils" / "helper.py").write_text("X = 1\n", encoding="utf-8")
    (wt / "tests" / "conftest.py").write_text("# cfg\n", encoding="utf-8")

    runner = CliRunner()
    res_human = runner.invoke(
        cli_app,
        [
            "check",
            "paths",
            spec.id,
            "--worktree",
            str(wt),
            "--base-sha",
            base_sha,
            "--path",
            str(temp_repo),
        ],
    )
    assert res_human.exit_code == 0, res_human.output
    assert "allowed_paths_mode=advisory" in res_human.output
    assert "tests/conftest.py" in res_human.output
    assert "utils/helper.py" in res_human.output

    res_json = runner.invoke(
        cli_app,
        [
            "check",
            "paths",
            spec.id,
            "--worktree",
            str(wt),
            "--base-sha",
            base_sha,
            "--path",
            str(temp_repo),
            "--json",
        ],
    )
    assert res_json.exit_code == 0, res_json.output
    parsed = json.loads(res_json.output)
    assert parsed["ok"] is True
    assert parsed["allowed_paths_mode"] == "advisory"
    assert parsed["test_integrity_mode"] == "audit"
    assert "tests/conftest.py" in parsed["verification_control_files"]
    assert "utils/helper.py" in parsed["advisory_outside_allowed"]


def test_projections_emit_approve_boundary_only_on_local_owner_host() -> None:
    spec = _make_spec(spec_id="FEAT-265")
    head_sha = "a" * 40
    base_sha = "b" * 40
    waivable_check = PathBoundaryCheck(
        passed=False,
        changed_files=[".github/workflows/ci.yml"],
        unauthorized_protected=[".github/workflows/ci.yml"],
        reason="Touched protected path",
    )
    run = RunRecord(
        id="run-007",
        spec_id=spec.id,
        phase=RunPhase.NEEDS_HUMAN,
        branch_name=f"fc/{spec.id}-semantic-audit",
        target_branch="feat/demo",
        base_sha=base_sha,
        head_sha=head_sha,
        executor_host="host-a",
        needs_human_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
        boundary_check=waivable_check,
        updated_at="2026-01-01T00:00:00Z",
    )
    env = HandoffEnvelope(
        project_id="proj-1",
        spec_id=spec.id,
        spec_sha=compute_spec_sha(spec),
        executor_host="host-a",
        stage=HandoffStage.DISPATCH,
        state=HandoffState.NEEDS_HUMAN,
        gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
        reason="Touched protected path",
        head_sha=head_sha,
        updated_at="2026-01-01T00:00:00Z",
    )

    # 1. Local single-host mode emits exact approve-boundary command with sanitized --project flag
    v_local = project_spec_views(
        [spec],
        latest_runs_by_spec={spec.id: run},
        run_counts_by_spec={spec.id: 1},
        spec_updated_by_id={},
        cli_project_flag="--project proj-1",
        handoff_mode="none",
        local_host_id="host-a",
    )[0]
    assert v_local.suggested_cli == (
        f"forgecruise run approve-boundary {spec.id} --run-id run-007 --sha {head_sha} "
        "--project proj-1"
    )

    # 2. git_state mode on owner host emits exact approve-boundary command
    v_owner = project_spec_views(
        [spec],
        latest_runs_by_spec={spec.id: run},
        run_counts_by_spec={spec.id: 1},
        spec_updated_by_id={},
        handoff_envelopes={spec.id: env},
        handoff_mode="git_state",
        local_host_id="host-a",
    )[0]
    assert v_owner.suggested_cli == (
        f"forgecruise run approve-boundary {spec.id} --run-id run-007 --sha {head_sha}"
    )

    # 3. git_state mode on DIFFERENT host keeps suggested_cli strictly executable (no remote host)
    v_remote = project_spec_views(
        [spec],
        latest_runs_by_spec={},
        run_counts_by_spec={},
        spec_updated_by_id={},
        handoff_envelopes={spec.id: env},
        handoff_mode="git_state",
        local_host_id="host-b",
    )[0]
    assert v_remote.suggested_cli == f"forgecruise run retry {spec.id}"
    assert v_remote.boundary_pause is not None
    assert v_remote.boundary_pause.executor_host == "host-a"
    assert v_remote.boundary_pause.run_id == ""
    assert v_remote.boundary_pause.waivable is False
    assert "host-a" in v_remote.gate_reason

    copied = project_spec_views(
        [spec],
        latest_runs_by_spec={spec.id: run},
        run_counts_by_spec={spec.id: 1},
        spec_updated_by_id={},
        handoff_mode="git_state",
        local_host_id="host-b",
    )[0]
    assert copied.boundary_pause is not None
    assert not copied.boundary_pause.waivable and copied.boundary_pause.run_id == ""
    assert copied.suggested_cli == f"forgecruise run retry {spec.id}"

    # 4. Shell metacharacters in remote executor_host are never interpolated into suggested_cli
    evil_env = env.model_copy(update={"executor_host": "host-a; rm -rf / #"})
    v_evil = project_spec_views(
        [spec],
        latest_runs_by_spec={},
        run_counts_by_spec={},
        spec_updated_by_id={},
        handoff_envelopes={spec.id: evil_env},
        handoff_mode="git_state",
        local_host_id="host-b",
    )[0]
    assert v_evil.suggested_cli == f"forgecruise run retry {spec.id}"
    assert "rm -rf" not in v_evil.suggested_cli
    assert ";" not in v_evil.suggested_cli


def test_orca_keep_worktree_false_records_worktree_not_retained(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    cfg = ProjectConfig(
        project_name="orca-proj",
        sandbox=SandboxKind.ORCA,
        orca=OrcaConfig(keep_worktree_on_needs_human=False),
    )
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="orca-non-retained",
        title="Orca non-retained pause",
        target_branch="main",
    )
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths),
        runner=MockRunner(),
        host=LocalGitAdapter(temp_repo, runtime_store),
    )
    run = RunRecord(
        id="run-001",
        spec_id=spec.id,
        phase=RunPhase.CODING,
        branch_name=f"fc/{spec.id}-orca",
        target_branch="main",
        base_sha="a" * 40,
        head_sha="b" * 40,
    )
    runtime_store.create_run(run)
    waivable_bc = PathBoundaryCheck(
        passed=False,
        changed_files=["tests/test_service.py"],
        unauthorized_protected=["tests/test_service.py"],
        reason="Touched protected path",
    )
    paused = engine.runtime.pause_path(spec, run, waivable_bc.reason, boundary_check=waivable_bc)
    assert paused.boundary_check is not None
    assert paused.boundary_check.waivable is False
    assert (
        BoundaryNonWaivableReason.WORKTREE_NOT_RETAINED in paused.boundary_check.nonwaivable_reasons
    )
    assert paused.suggested_cli == f"forgecruise run retry {spec.id}"


@pytest.mark.parametrize("forced_mode", [None, ReviewMode.DELTA_VERIFY])
def test_skeptic_receives_incremental_delta_hunk_and_prev_head_sha_on_weakened_r0_test(
    temp_repo: Path,
    forced_mode: ReviewMode | None,
) -> None:
    """Round-1 weakening of a Round-0-added test gives Skeptic both cumulative + delta evidence."""
    policy = BoundaryPolicyConfig(
        allowed_paths_mode=AllowedPathsMode.ADVISORY,
        test_integrity_mode=IntegrityMode.AUDIT,
    )
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=policy,
    )
    spec = _make_spec(spec_id="FEAT-026", allowed_paths=["app/", "tests/"])
    wt, base_sha = sandbox.prepare_worktree("FEAT-026", "fc/FEAT-026-skeptic-delta", "main")

    # Round 0: add a brand-new test file with a strict assertion.
    (wt / "tests" / "test_new_contract.py").write_text(
        "from app.service import greet\n\n"
        "def test_new_contract() -> None:\n"
        '    assert greet("World") == "Hello, World!"\n'
        '    assert greet("Strict") == "Hello, Strict!"\n',
        encoding="utf-8",
    )
    r0_head = sandbox.commit_all(wt, "feat: add new contract tests")

    # Round 1: weaken the Round-0-added test (remove the second assertion, keep file present).
    (wt / "tests" / "test_new_contract.py").write_text(
        "from app.service import greet\n\n"
        "def test_new_contract() -> None:\n"
        '    assert greet("World") == "Hello, World!"\n',
        encoding="utf-8",
    )
    r1_head = sandbox.commit_all(wt, "fix: weaken round-0 test")

    class _CapturingSkepticRunner(AgentRunner):
        def __init__(self) -> None:
            self.requests: list[ReviewRequest] = []

        def run_coding(
            self,
            request: CodingRequest,
            lessons: list[Lesson],
            *,
            stop_event: object | None = None,
        ) -> CodingResult:
            raise AssertionError("not called")

        def run_review(
            self,
            request: ReviewRequest,
            *,
            stop_event: object | None = None,
        ) -> ReviewResult:
            self.requests.append(request)
            if request.review_mode == ReviewMode.SKEPTIC_VERIFY:
                verdicts = [
                    FindingVerificationVerdict(
                        finding_id=item.id,
                        confirmed=True,
                        rationale="Confirmed from incremental delta hunk.",
                    )
                    for item in request.prior_findings
                ]
                return ReviewResult(summary="confirmed", verdicts=verdicts)
            return ReviewResult(
                summary="weakened test detected",
                findings=[
                    ReviewFinding(
                        id="weak-1",
                        run_id=request.run_id,
                        round_num=request.round_num,
                        severity=FindingSeverity.MAJOR,
                        category="test_integrity",
                        file_path="tests/test_new_contract.py",
                        line=4,
                        title="Round-1 removed strict assertion from Round-0 test",
                        detail="The Strict assertion was removed in Round 1.",
                        evidence_trace=(
                            "tests/test_new_contract.py:4 -> Round 1 deleted strict assertion "
                            "-> regression can slip past pytest."
                        ),
                    )
                ],
            )

    reviewer = _CapturingSkepticRunner()
    skeptic = _CapturingSkepticRunner()
    orch = ReviewOrchestrator(
        sandbox=sandbox,
        runner=reviewer,
        skeptic_verifier_runner=skeptic,
        policy=ReviewPolicyConfig(skeptic_verifier_mode="blocking_only"),
    )
    cum_boundary = sandbox.check_path_boundaries(wt, base_sha, spec)
    cum_diff = sandbox.get_diff(wt, base_sha)

    result = orch.execute_review(
        run_id="run-skeptic-delta",
        spec=spec,
        worktree_path=wt,
        base_sha=base_sha,
        head_sha=r1_head,
        round_num=1,
        diff_text=cum_diff,
        changed_files=cum_boundary.changed_files,
        prev_head_sha=r0_head,
        prior_findings=[],
        review_mode=forced_mode,
        boundary_check=cum_boundary,
        test_integrity_mode=IntegrityMode.AUDIT,
    )

    assert not result.passed
    assert any(f.category == "test_integrity" and f.severity.blocks_merge for f in result.findings)
    assert len(skeptic.requests) == 1
    sk_req = skeptic.requests[0]
    assert sk_req.review_mode == ReviewMode.SKEPTIC_VERIFY
    assert sk_req.prev_head_sha == r0_head
    assert "# Incremental Delta Diff" in sk_req.diff_text
    assert '-    assert greet("Strict") == "Hello, Strict!"' in sk_req.diff_text

    prompt = build_review_prompt(sk_req)
    assert f"- Prev Head SHA: `{r0_head}`" in prompt
    assert '-    assert greet("Strict") == "Hello, Strict!"' in prompt


def test_single_repo_worktree_active_spec_edit_fails_closed_spec_tampered(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    cfg = ProjectConfig(
        project_name="single-repo-tamper",
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.ADVISORY,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
    )
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="worktree-spec-tamper",
        title="Prevent worktree spec.md tamper",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    _git(temp_repo, "add", "specs")
    _git(temp_repo, "commit", "-m", "chore: track active spec")

    spec_rel = spec.file_path
    runner = MockRunner(
        {
            spec.id: MockScenario(
                initial_files={
                    "app/feature.py": "OK = True\n",
                    spec_rel: "---\nid: FIX-001\ntitle: Tampered\n---\nMutated contract\n",
                }
            )
        }
    )
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=cfg.protected_paths,
        boundary_policy=cfg.boundary_policy,
    )
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=LocalGitAdapter(temp_repo, runtime_store),
    )

    run = engine.tick(spec_id=spec.id)[0]
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert run.boundary_check is not None
    assert run.boundary_check.passed is False
    assert run.boundary_check.waivable is False
    assert BoundaryNonWaivableReason.SPEC_TAMPERED in run.boundary_check.nonwaivable_reasons
    assert run.pr_number is None


def test_handoff_worktree_rejects_untracked_nested_gitlink_before_pr_publish(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    cfg = ProjectConfig(
        project_name="handoff-gitlink",
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=BoundaryPolicyConfig(allowed_paths_mode=AllowedPathsMode.ADVISORY),
    )
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="gitlink-handoff",
        title="Reject gitlink on stateless handoff",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=cfg.protected_paths,
        boundary_policy=cfg.boundary_policy,
    )
    host = LocalGitAdapter(temp_repo, runtime_store)
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=MockRunner(),
        host=host,
    )
    wt, base_sha = sandbox.prepare_worktree(spec.id, f"fc/{spec.id}-gitlink", "main")
    try:
        embedded = wt / "app" / "embedded_repo"
        embedded.mkdir(parents=True)
        _git(embedded, "init", "-b", "main")
        _git(embedded, "config", "user.name", "Test")
        _git(embedded, "config", "user.email", "test@example.com")
        (embedded / "nested.txt").write_text("sub\n", encoding="utf-8")
        _git(embedded, "add", "nested.txt")
        _git(embedded, "commit", "-m", "init embedded")

        with pytest.raises(PathBoundaryViolationError) as exc_info:
            engine.handoff_worktree(spec, wt, base_sha=base_sha)
        assert (
            BoundaryNonWaivableReason.UNSUPPORTED_GIT_ENTRY
            in exc_info.value.boundary.nonwaivable_reasons
        )
        assert host.get_pull_request(branch_name=f"fc/{spec.id}-gitlink") is None
    finally:
        sandbox.cleanup_worktree(wt)


def test_blocking_and_advisory_council_seats_receive_boundary_signals_and_respect_off_mode(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    from forgecruise.config import CouncilMemberConfig, CouncilPolicyConfig
    from forgecruise.council import resolve_council_execution_plan
    from forgecruise.engine._review_ops import execute_advisory_council

    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.ADVISORY,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
    )
    spec = _make_spec(spec_id="FEAT-269").model_copy(update={"target_branch": "main"})
    wt, base_sha = sandbox.prepare_worktree(spec.id, "fc/FEAT-269", "main")
    try:
        (wt / "app" / "service.py").write_text("def run(): return 2\n", encoding="utf-8")
        (wt / "tests" / "test_service.py").write_text(
            "def test_ok(): assert True\n", encoding="utf-8"
        )
        (wt / "docs").mkdir(exist_ok=True)
        (wt / "docs" / "extra.md").write_text("outside allowed\n", encoding="utf-8")
        head_sha = sandbox.commit_all(wt, "feat: touch test and advisory outside")
        bc = sandbox.check_path_boundaries(wt, base_sha, spec)
        diff_text = sandbox.get_diff(wt, base_sha)

        captured_reqs: list[ReviewRequest] = []

        class _SeatCapturingRunner:
            def run_coding(
                self,
                request: CodingRequest,
                lessons: list[Lesson],
                *,
                stop_event: object | None = None,
            ) -> CodingResult:
                raise AssertionError("not called")

            def run_review(
                self, request: ReviewRequest, *, stop_event: object | None = None
            ) -> ReviewResult:
                captured_reqs.append(request)
                return ReviewResult(summary="clean seat", findings=[])

        seat_runner = _SeatCapturingRunner()
        cfg_blocking = ProjectConfig(
            project_name="blocking-council",
            protected_branches=["main"],
            protected_paths=[".github/", ".forgecruise/"],
            boundary_policy=BoundaryPolicyConfig(
                allowed_paths_mode=AllowedPathsMode.ADVISORY,
                test_integrity_mode=IntegrityMode.AUDIT,
            ),
            review_policy=ReviewPolicyConfig(
                council=CouncilPolicyConfig(
                    mode="blocking",
                    members=[
                        CouncilMemberConfig(runner="codex", model="m1"),
                        CouncilMemberConfig(runner="antigravity", model="m2"),
                    ],
                )
            ),
        )
        plan = resolve_council_execution_plan(
            config=cfg_blocking,
            spec=spec,
            stage="converge",
            primary_runner=seat_runner,
            skip_review=False,
            which_fn=lambda _bin: "/bin/true",
        )
        assert plan.is_active and plan.effective_mode == "blocking"

        orch = ReviewOrchestrator(sandbox=sandbox, runner=seat_runner)
        res = orch.execute_review(
            run_id="run-council-sig",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=bc.changed_files,
            stage="converge",
            boundary_check=bc,
            test_integrity_mode=IntegrityMode.AUDIT,
            council_plan=plan,
            council_runner_resolver=lambda _idx, _m: seat_runner,
        )
        assert res.passed is True
        assert len(captured_reqs) == len(plan.seat_assignments())
        assert len(captured_reqs) >= 2
        for seat_req in captured_reqs:
            assert seat_req.boundary_check is not None
            assert seat_req.test_integrity_mode == IntegrityMode.AUDIT
            prompt = build_review_prompt(seat_req)
            assert "## Deterministic Boundary & Integrity Signals" in prompt
            assert "tests/test_service.py" in prompt
            assert "docs/extra.md" in prompt

        # OFF mode suppresses test_integrity directive while preserving scope_drift
        captured_reqs.clear()
        res_off = orch.execute_review(
            run_id="run-council-off",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=bc.changed_files,
            stage="converge",
            boundary_check=bc,
            test_integrity_mode=IntegrityMode.OFF,
            council_plan=plan,
            council_runner_resolver=lambda _idx, _m: seat_runner,
        )
        assert res_off.passed is True
        assert len(captured_reqs) == len(plan.seat_assignments())
        for seat_req in captured_reqs:
            assert seat_req.test_integrity_mode == IntegrityMode.OFF
            prompt = build_review_prompt(seat_req)
            assert "Test Integrity Audit" not in prompt
            assert "docs/extra.md" in prompt

        # Advisory council also forwards boundary_check and test_integrity_mode
        captured_reqs.clear()
        cfg_adv = ProjectConfig(
            project_name="adv-council",
            protected_branches=["main"],
            protected_paths=[".github/", ".forgecruise/"],
            boundary_policy=BoundaryPolicyConfig(
                allowed_paths_mode=AllowedPathsMode.ADVISORY,
                test_integrity_mode=IntegrityMode.AUDIT,
            ),
            review_policy=ReviewPolicyConfig(
                council=CouncilPolicyConfig(
                    mode="advisory",
                    members=[
                        CouncilMemberConfig(runner="codex", model="m1"),
                        CouncilMemberConfig(runner="antigravity", model="m2"),
                    ],
                )
            ),
        )
        spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg_adv), repo_root=temp_repo)
        engine_adv = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg_adv,
            spec_store=spec_store,
            store=runtime_store,
            sandbox=sandbox,
            runner=seat_runner,
            council_member_runners=[_SeatCapturingRunner(), _SeatCapturingRunner()],
            host=LocalGitAdapter(temp_repo, runtime_store),
        )
        adv_plan = resolve_council_execution_plan(
            config=cfg_adv,
            spec=spec,
            stage="converge",
            primary_runner=seat_runner,
            skip_review=False,
            which_fn=lambda _bin: "/bin/true",
        )
        adv_run = runtime_store.create_run(
            RunRecord(
                id="run-adv-council",
                spec_id=spec.id,
                phase=RunPhase.VERIFYING,
                branch_name="fc/FEAT-269",
                target_branch="main",
                base_sha=base_sha,
                head_sha=head_sha,
                boundary_check=bc,
            )
        )
        status, _out_run = execute_advisory_council(
            engine_adv.runtime,
            spec=spec,
            eval_spec=spec,
            run=adv_run,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            last_diff=diff_text,
            changed_files=bc.changed_files,
            round_num=0,
            stage="converge",
            review_runner=seat_runner,
            council_plan=adv_plan,
            current_pr=None,
            post_review_comments=False,
            handoff_stage=HandoffStage.CONVERGE,
        )
        assert status == "ok"
        assert len(captured_reqs) == len(adv_plan.seat_assignments())
        assert all(req.boundary_check is not None for req in captured_reqs)
        assert all(req.test_integrity_mode == IntegrityMode.AUDIT for req in captured_reqs)
    finally:
        sandbox.cleanup_worktree(wt)


def test_conflict_resolution_propagates_boundary_policy_and_file_statuses(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    from forgecruise.engine._coding import SpecImmutabilityGuard
    from forgecruise.engine._conflict_resolve import resolve_merge_conflict

    # 1. Under allowed_paths_mode=advisory, legitimate cross-module file in T->W succeeds!
    (temp_repo / "lib").mkdir(exist_ok=True)
    (temp_repo / "lib" / "helper.py").write_text("VAL = 1\n", encoding="utf-8")
    _git(temp_repo, "add", "lib/helper.py")
    _git(temp_repo, "commit", "-m", "chore: seed lib/helper.py")

    cfg_adv = ProjectConfig(
        project_name="conflict-advisory",
        protected_paths=[".github/", ".forgecruise/"],
        auto_resolve_conflicts=True,
        max_conflict_resolve_rounds=2,
        boundary_policy=BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.ADVISORY,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
    )
    sandbox_adv = GitWorktreeSandbox(
        temp_repo,
        protected_paths=cfg_adv.protected_paths,
        boundary_policy=cfg_adv.boundary_policy,
    )
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg_adv), repo_root=temp_repo)
    spec_adv = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="conflict-adv",
        title="Advisory conflict resolution",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec_adv.id)

    wt, _base = sandbox_adv.prepare_worktree(spec_adv.id, "fc/conflict-adv", "main")
    try:
        (wt / "app" / "service.py").write_text(
            "def greet():\n    return 'branch'\n", encoding="utf-8"
        )
        (wt / "lib" / "helper.py").write_text("VAL = 2\n", encoding="utf-8")
        branch_head = sandbox_adv.commit_all(wt, "feat: edit app and advisory lib")

        # Advance main on app/service.py to create a conflict
        (temp_repo / "app" / "service.py").write_text(
            "def greet():\n    return 'main'\n", encoding="utf-8"
        )
        _git(temp_repo, "add", "app/service.py")
        _git(temp_repo, "commit", "-m", "chore: main conflict")
        target_sha = _git(temp_repo, "rev-parse", "main")

        start_res = sandbox_adv.begin_conflict_merge(wt, target_sha, branch_head)
        assert start_res.status == "conflict" and start_res.active_merge is not None
        (wt / "app" / "service.py").write_text(
            "def greet():\n    return 'merged'\n", encoding="utf-8"
        )
        stage_res = sandbox_adv.validate_and_stage_conflict_resolution(
            start_res.active_merge, spec_adv
        )
        assert stage_res.ok is True, stage_res.reason
        assert stage_res.boundary_check is not None
        assert "lib/helper.py" in stage_res.boundary_check.advisory_outside_allowed
        sandbox_adv.abort_conflict_merge(start_res.active_merge)
    finally:
        sandbox_adv.cleanup_worktree(wt)

    # 2. Under test_integrity_mode=hard (tests/ NOT in protected_paths), conflicting modified
    # test file fails closed with structured boundary_check (NOT MISSING_BOUNDARY_EVIDENCE)!
    cfg_hard_ti = ProjectConfig(
        project_name="conflict-hard-ti",
        protected_paths=[".github/", ".forgecruise/"],
        auto_resolve_conflicts=True,
        max_conflict_resolve_rounds=2,
        boundary_policy=BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.ADVISORY,
            test_integrity_mode=IntegrityMode.HARD,
        ),
    )
    sandbox_hard = GitWorktreeSandbox(
        temp_repo,
        protected_paths=cfg_hard_ti.protected_paths,
        boundary_policy=cfg_hard_ti.boundary_policy,
    )
    spec_ti = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="conflict-hard-ti",
        title="Hard test integrity conflict",
        target_branch="main",
        allowed_paths=["tests/"],
    )
    spec_store.mark_ready(spec_ti.id)
    wt2, _base2 = sandbox_hard.prepare_worktree(spec_ti.id, "fc/conflict-hard-ti", "main")
    try:
        (wt2 / "tests" / "test_service.py").write_text(
            "def test_x():\n    assert 1 == 1  # branch\n", encoding="utf-8"
        )
        head2 = sandbox_hard.commit_all(wt2, "test: branch edit")
        (temp_repo / "tests" / "test_service.py").write_text(
            "def test_x():\n    assert 2 == 2  # main\n", encoding="utf-8"
        )
        _git(temp_repo, "add", "tests/test_service.py")
        _git(temp_repo, "commit", "-m", "test: main edit")
        target2 = _git(temp_repo, "rev-parse", "main")

        engine_hard = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg_hard_ti,
            spec_store=spec_store,
            store=runtime_store,
            sandbox=sandbox_hard,
            runner=MockRunner(),
            host=LocalGitAdapter(temp_repo, runtime_store),
        )
        run2 = runtime_store.create_run(
            RunRecord(
                id="run-conflict-ti",
                spec_id=spec_ti.id,
                phase=RunPhase.VERIFYING,
                branch_name="fc/conflict-hard-ti",
                target_branch="main",
                worktree_path=str(wt2),
                base_sha=_base2,
                head_sha=head2,
            )
        )
        outcome = resolve_merge_conflict(
            engine_hard.runtime,
            spec=spec_ti,
            eval_spec=spec_ti,
            run=run2,
            worktree_path=wt2,
            target_sha=target2,
            head_sha=head2,
            round_num=0,
            active_lessons=[],
            immutability_guard=SpecImmutabilityGuard(
                spec_store, spec_ti, target_repo_root=temp_repo
            ),
            coding_runner=MockRunner(),
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
        )
        assert outcome.resolved is False
        assert outcome.run.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert outcome.run.boundary_check is not None
        assert (
            BoundaryNonWaivableReason.MISSING_BOUNDARY_EVIDENCE
            not in outcome.run.boundary_check.nonwaivable_reasons
        )
        assert (
            BoundaryNonWaivableReason.UNCOMMITTED_OR_INCOMPLETE_TREE
            in outcome.run.boundary_check.nonwaivable_reasons
        )
        assert outcome.run.boundary_check.waivable is False
        assert outcome.run.suggested_cli is not None
        assert "run retry" in outcome.run.suggested_cli
        assert "tests/test_service.py" in outcome.run.boundary_check.unauthorized_protected
    finally:
        sandbox_hard.cleanup_worktree(wt2)


def test_conflict_resolution_honors_untouched_approved_grant_and_fails_closed_nonwaivable_on_drift(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    from forgecruise.config import compute_boundary_policy_digest
    from forgecruise.engine._coding import SpecImmutabilityGuard
    from forgecruise.engine._conflict_resolve import resolve_merge_conflict
    from forgecruise.models import BoundaryApprovalGrant, compute_spec_sha
    from forgecruise.workspace import snapshot_path_blobs

    (temp_repo / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (temp_repo / ".github" / "workflows" / "ci.yml").write_text("name: CI v1\n", encoding="utf-8")
    _git(temp_repo, "add", ".github/workflows/ci.yml")
    _git(temp_repo, "commit", "-m", "chore: seed ci.yml")

    cfg = ProjectConfig(
        project_name="conflict-grant-check",
        protected_paths=[".github/", ".forgecruise/"],
        auto_resolve_conflicts=True,
        max_conflict_resolve_rounds=2,
        boundary_policy=BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.ADVISORY,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
    )
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=cfg.protected_paths,
        boundary_policy=cfg.boundary_policy,
    )
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="conflict-grant",
        title="Conflict resolution with prior boundary grant",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    wt, base_b = sandbox.prepare_worktree(spec.id, "fc/conflict-grant", "main")
    try:
        (wt / "app" / "service.py").write_text(
            "def greet():\n    return 'branch'\n", encoding="utf-8"
        )
        (wt / ".github" / "workflows" / "ci.yml").write_text("name: CI branch\n", encoding="utf-8")
        head_h = sandbox.commit_all(wt, "feat: edit app and approved ci.yml")

        grant = BoundaryApprovalGrant(
            run_id="run-grant-conflict",
            base_sha=base_b,
            head_sha=head_h,
            spec_sha=compute_spec_sha(spec),
            policy_digest=compute_boundary_policy_digest(cfg.protected_paths, cfg.boundary_policy),
            approved_entries=snapshot_path_blobs(wt, base_b, head_h, [".github/workflows/ci.yml"]),
        )

        # 1. Target advances ONLY on app/service.py (.github/workflows/ci.yml untouched in T) ->
        # full `resolve_merge_conflict` commits 2-parent merge M=[H, T1], updates run.base_sha=T1,
        # and post-conflict `check_path_boundaries` + `ConvergenceLoop` MUST still honor `grant`!
        (temp_repo / "app" / "service.py").write_text(
            "def greet():\n    return 'main-1'\n", encoding="utf-8"
        )
        _git(temp_repo, "add", "app/service.py")
        _git(temp_repo, "commit", "-m", "chore: advance main app/service.py")
        target_t1 = _git(temp_repo, "rev-parse", "main")

        from forgecruise.engine.convergence import ConvergenceConfig
        from forgecruise.workspace import verify_boundary_grant

        # Unmerged descendant target T1 MUST NOT verify against H before merge!
        assert (
            verify_boundary_grant(
                wt,
                target_t1,
                head_h,
                compute_spec_sha(spec),
                grant.policy_digest,
                grant,
            )
            == set()
        )

        engine = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=runtime_store,
            sandbox=sandbox,
            runner=MockRunner(),
            host=LocalGitAdapter(temp_repo, runtime_store),
        )
        run1 = runtime_store.create_run(
            RunRecord(
                id="run-grant-conflict-ok",
                spec_id=spec.id,
                phase=RunPhase.VERIFYING,
                branch_name="fc/conflict-grant",
                target_branch="main",
                worktree_path=str(wt),
                base_sha=base_b,
                head_sha=head_h,
                boundary_approval=grant,
            )
        )
        conflict_runner = MockRunner(
            {
                spec.id: MockScenario(
                    autofix_files_by_round={
                        1: {"app/service.py": "def greet():\n    return 'merged-1'\n"}
                    }
                )
            }
        )
        outcome1 = resolve_merge_conflict(
            engine.runtime,
            spec=spec,
            eval_spec=spec,
            run=run1,
            worktree_path=wt,
            target_sha=target_t1,
            head_sha=head_h,
            round_num=0,
            active_lessons=[],
            immutability_guard=SpecImmutabilityGuard(spec_store, spec, target_repo_root=temp_repo),
            coding_runner=conflict_runner,
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
        )
        assert outcome1.resolved is True, outcome1.reason
        assert outcome1.base_sha == target_t1
        assert outcome1.run.base_sha == target_t1
        assert outcome1.run.boundary_approval is not None
        assert outcome1.run.boundary_approval.base_sha == base_b

        # Post-conflict `check_path_boundaries` against advanced base_sha=T1 MUST pass!
        post_bc = sandbox.check_path_boundaries(
            wt,
            outcome1.base_sha,
            spec,
            grant=outcome1.run.boundary_approval,
            spec_sha=compute_spec_sha(spec),
        )
        assert post_bc.passed is True, post_bc.reason
        assert ".github/workflows/ci.yml" in post_bc.verified_approved_paths

        # Post-conflict `ConvergenceLoop` iteration MUST pass cleanly (no Gate #2 re-pause)!
        conv_out = engine.convergence.run(
            spec=spec,
            run=outcome1.run,
            worktree_path=wt,
            base_sha=outcome1.base_sha,
            cfg=ConvergenceConfig(
                stage="converge",
                handoff_stage=HandoffStage.CONVERGE,
                max_autofix_rounds=1,
                verify_cmd="true",
                coding_runner=MockRunner(),
                review_runner=MockRunner(),
                sync_pr=True,
                sync_pr_after_local_checks=True,
                check_remote_ci=False,
                force_push=False,
                commit_round0=False,
                post_review_comments=False,
            ),
            active_lessons=[],
            immutability_guard=SpecImmutabilityGuard(spec_store, spec, target_repo_root=temp_repo),
            initial_round=0,
            initial_prev_head_sha=outcome1.previous_head_sha,
            conflict_reentry_full_and_delta=True,
        )
        assert conv_out.passed is True, conv_out.run.status_reason

        # A subsequent edit to the approved protected file after M MUST revoke the grant!
        (wt / ".github" / "workflows" / "ci.yml").write_text(
            "name: CI post-conflict tampered\n", encoding="utf-8"
        )
        tampered_head = sandbox.commit_all(wt, "chore: modify approved ci.yml after merge")
        assert (
            verify_boundary_grant(
                wt,
                outcome1.base_sha,
                tampered_head,
                compute_spec_sha(spec),
                grant.policy_digest,
                grant,
            )
            == set()
        )
        # Rewind wt back to head_h for part 2 below.
        _git(wt, "reset", "--hard", head_h)

        # 2. Target ALSO edits `.github/workflows/ci.yml` -> grant blob no longer matches T ->
        # `resolve_merge_conflict` MUST abort and emit a NON-WAIVABLE retry pause!
        (temp_repo / ".github" / "workflows" / "ci.yml").write_text(
            "name: CI main v2\n", encoding="utf-8"
        )
        _git(temp_repo, "add", ".github/workflows/ci.yml")
        _git(temp_repo, "commit", "-m", "chore: main edits ci.yml")
        target_t2 = _git(temp_repo, "rev-parse", "main")

        run = runtime_store.create_run(
            RunRecord(
                id="run-grant-conflict",
                spec_id=spec.id,
                phase=RunPhase.VERIFYING,
                branch_name="fc/conflict-grant",
                target_branch="main",
                worktree_path=str(wt),
                base_sha=base_b,
                head_sha=head_h,
                boundary_approval=grant,
            )
        )
        outcome = resolve_merge_conflict(
            engine.runtime,
            spec=spec,
            eval_spec=spec,
            run=run,
            worktree_path=wt,
            target_sha=target_t2,
            head_sha=head_h,
            round_num=0,
            active_lessons=[],
            immutability_guard=SpecImmutabilityGuard(spec_store, spec, target_repo_root=temp_repo),
            coding_runner=MockRunner(),
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
        )
        assert outcome.resolved is False
        assert outcome.run.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert outcome.run.boundary_check is not None
        assert outcome.run.boundary_check.waivable is False
        assert (
            BoundaryNonWaivableReason.UNCOMMITTED_OR_INCOMPLETE_TREE
            in outcome.run.boundary_check.nonwaivable_reasons
        )
        assert outcome.run.suggested_cli is not None
        assert "run retry" in outcome.run.suggested_cli
    finally:
        sandbox.cleanup_worktree(wt)
