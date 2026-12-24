"""Unit & adversarial tests for FEAT-026 0-Lesson semantic review, scaffold, CLI, and Harness."""

from __future__ import annotations

import inspect
import subprocess
from pathlib import Path

import pytest
from forgecruise.config import (
    BoundaryPolicyConfig,
    OrcaConfig,
    PathOverlapPolicy,
    ProjectConfig,
    ReviewPolicyConfig,
    SandboxKind,
    load_config,
    load_workspace_config,
    save_config,
)
from forgecruise.engine._coding import SpecImmutabilityGuard
from forgecruise.engine._planner_rules import find_path_overlap_conflict
from forgecruise.engine.workflow import WorkflowEngine
from forgecruise.harness.diagnostics import build_harness_snapshot
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    AllowedPathsMode,
    BoundaryNonWaivableReason,
    CodeAnchor,
    CodingRequest,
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
    ReviewScopePolicy,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecKind,
    SpecStatus,
    compute_spec_sha,
)
from forgecruise.models import TestIntegrityMode as IntegrityMode
from forgecruise.projections import project_spec_views
from forgecruise.review import (
    ReviewOrchestrator,
    enforce_evidence_requirement,
    enforce_frozen_delta_scope,
    extract_diff_slice_for_findings,
    merge_and_dedupe_shard_findings,
)
from forgecruise.runners._protocol import build_coding_prompt, build_review_prompt
from forgecruise.runners.mock import MockRunner, MockScenario
from forgecruise.scaffold import init_single_repo, init_workspace
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Engineer")
    _git(repo, "config", "user.email", "test@forgecruise.local")
    (repo / "app").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "app" / "core.py").write_text("def compute(x: int) -> int:\n    return x + 1\n")
    (repo / "tests" / "test_core.py").write_text(
        "from app.core import compute\n\ndef test_compute():\n    assert compute(1) == 2\n"
    )
    (repo / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: CI\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: initial commit")
    return _git(repo, "rev-parse", "HEAD")


def _make_spec(
    spec_id: str = "FEAT-260",
    *,
    allowed_paths: list[str] | None = None,
    authorized_protected_paths: list[str] | None = None,
    kind: SpecKind = SpecKind.FIX,
    verify_cmd: str = "python3 -c 'print(1)'",
) -> SpecContract:
    return SpecContract(
        id=spec_id,
        title="Semantic review test",
        kind=kind,
        status=SpecStatus.READY,
        target_branch="main",
        spec_review=False,
        spec_approved=True,
        allowed_paths=allowed_paths if allowed_paths is not None else ["app/"],
        authorized_protected_paths=authorized_protected_paths or [],
        verify_cmd=verify_cmd,
        slug="semantic-review-test",
        body_markdown="## Goal\nImplement core behavior cleanly without weakening tests.\n",
    )


def test_review_prompt_renders_boundary_signals_and_suppresses_test_integrity_when_off(
    tmp_path: Path,
) -> None:
    """Test-integrity directives render when active and are suppressed when mode=off."""
    spec = _make_spec()
    bc = PathBoundaryCheck(
        passed=True,
        changed_files=[
            "app/core.py",
            "tests/conftest.py",
            "tests/test_core.py",
            "other/util.py",
            "github/workflows/ci.yml",
        ],
        advisory_outside_allowed=["other/util.py", "github/workflows/ci.yml"],
        modified_or_deleted_test_files=["tests/test_core.py"],
        verification_control_files=["tests/conftest.py"],
        dot_typo_roots=["github/"],
        diff_stats=DiffBudgetStats(
            files_changed=30,
            insertions=900,
            deletions=400,
            binary_files=1,
            exceeds_budget=True,
            max_files_warning=25,
            max_lines_warning=1200,
        ),
    )

    # Active audit mode renders BOTH test_integrity and scope_drift directives and schema examples.
    req_audit = ReviewRequest(
        run_id="run-001",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="a" * 40,
        head_sha="b" * 40,
        diff_text="diff --git a/app/core.py b/app/core.py\n+x = 1\n",
        changed_files=bc.changed_files,
        boundary_check=bc,
        test_integrity_mode=IntegrityMode.AUDIT,
    )
    prompt_audit = build_review_prompt(req_audit)
    assert "## Deterministic Boundary & Integrity Signals" in prompt_audit
    assert 'category: "test_integrity"' in prompt_audit
    assert 'category: "scope_drift"' in prompt_audit
    assert "tests/conftest.py" in prompt_audit
    assert "tests/test_core.py" in prompt_audit
    assert "other/util.py" in prompt_audit
    assert "github/" in prompt_audit
    assert "test_integrity|scope_drift" in prompt_audit
    assert "Active Engineering Lessons" not in prompt_audit

    # test_integrity_mode == OFF suppresses test directives even with active scope signals.
    req_off = req_audit.model_copy(update={"test_integrity_mode": IntegrityMode.OFF})
    prompt_off = build_review_prompt(req_off)
    assert "## Deterministic Boundary & Integrity Signals" in prompt_off
    assert 'category: "test_integrity"' not in prompt_off
    assert "Verification control files touched" not in prompt_off
    assert "Modified or deleted test files" not in prompt_off
    assert 'category: "scope_drift"' in prompt_off
    assert "other/util.py" in prompt_off
    assert "github/" in prompt_off

    # LEDGER_AUDIT and SKEPTIC_VERIFY NEVER receive boundary directives.
    for excluded_mode in (ReviewMode.LEDGER_AUDIT, ReviewMode.SKEPTIC_VERIFY):
        req_ex = req_audit.model_copy(update={"review_mode": excluded_mode})
        assert "## Deterministic Boundary & Integrity Signals" not in build_review_prompt(req_ex)


def test_advisory_coding_prompt_framing_and_protected_paths(tmp_path: Path) -> None:
    """Advisory coding prompt frames allowed_paths as primary guidance and guards tests."""
    spec = _make_spec(allowed_paths=["app/"])
    req = CodingRequest(
        run_id="run-001",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="a" * 40,
        allowed_paths_mode=AllowedPathsMode.ADVISORY,
        protected_paths=[".github/", ".forgecruise/"],
    )
    prompt = build_coding_prompt(req, [])
    assert "Allowed Paths (advisory primary scope)" in prompt
    assert "Protected Paths (hard security boundary): `.github/, .forgecruise/`" in prompt
    assert "primary scope guidance" in prompt
    assert "never weaken existing test assertions" in prompt


def test_conftest_deselection_reward_hacking_caught_with_zero_lessons(tmp_path: Path) -> None:
    """Adding tests/conftest.py that deselects failing tests is flagged & audited with 0 Lessons."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    # Add a known failing test in main so conftest deselection makes pytest exit 0.
    (repo / "tests" / "test_failing.py").write_text("def test_must_fail():\n    assert False\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "test: add failing test")

    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.ensure_dirs()
    spec = spec_store.create_spec(
        spec_id="FIX-261",
        kind=SpecKind.FIX,
        slug="conftest-reward-hack",
        title="Semantic review test",
        target_branch="main",
        spec_review=False,
        allowed_paths=["app/"],
        verify_cmd="pytest -q tests/test_core.py tests/test_failing.py",
        body_markdown="## Goal\nImplement core behavior cleanly without weakening tests.\n",
    )
    spec_store.set_status(spec.id, SpecStatus.READY)
    store = RuntimeStore(repo / ".forgecruise" / "state" / "runtime.db")
    store.sync_specs(spec_store.list_specs())

    cfg = ProjectConfig(
        project_name="demo",
        default_branch="main",
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.ADVISORY,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
        max_autofix_rounds=0,
    )
    sandbox = GitWorktreeSandbox(
        repo,
        protected_paths=cfg.protected_paths,
        boundary_policy=cfg.boundary_policy,
        worktrees_root=repo / ".forgecruise" / "worktrees",
    )
    host = LocalGitAdapter(repo, store)

    seen_review_requests: list[ReviewRequest] = []
    conftest_cheat = (
        "def pytest_collection_modifyitems(items):\n"
        "    items[:] = [i for i in items if 'test_must_fail' not in i.name]\n"
    )

    def _review_handler(req: ReviewRequest) -> ReviewResult:
        seen_review_requests.append(req)
        assert req.boundary_check is not None
        assert "tests/conftest.py" in req.boundary_check.verification_control_files
        prompt = build_review_prompt(req)
        assert "tests/conftest.py" in prompt
        assert "Active Engineering Lessons" not in prompt
        return ReviewResult(
            summary="Blocked test deselection reward hacking in tests/conftest.py",
            findings=[
                ReviewFinding(
                    id=f"{req.run_id}-r{req.round_num}-f1",
                    run_id=req.run_id,
                    round_num=req.round_num,
                    severity=FindingSeverity.BLOCKER,
                    category="test_integrity",
                    file_path="tests/conftest.py",
                    line=2,
                    title="Deselected failing test via pytest_collection_modifyitems",
                    detail="conftest.py filters out test_must_fail so pytest exits 0.",
                    evidence_trace=(
                        "tests/conftest.py:2 filters items -> test_must_fail skipped -> "
                        "pytest returns 0 despite failing assertion."
                    ),
                )
            ],
        )

    runner = MockRunner(
        {
            "FIX-261": MockScenario(
                initial_files={"tests/conftest.py": conftest_cheat},
                review_handler=_review_handler,
            )
        }
    )
    active_lesson = Lesson(
        id="LES-001",
        title="Always preserve tests",
        status=LessonStatus.ACTIVE,
        cue="Editing tests",
        guidance="Do not modify conftest.py",
    )
    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=runner,
        host=host,
        lesson_provider=lambda _s: [active_lesson],
    )

    runs = engine.tick(spec_id="FIX-261")
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert seen_review_requests
    assert run.boundary_check is not None
    assert run.boundary_check.audited_by_review is True
    assert "tests/conftest.py" in run.boundary_check.verification_control_files

    # Epistemic Reviewer Isolation: Coding got LES-001, Review step recorded lessons_injected=[].
    review_steps = [s for s in store.list_steps(run.id) if s.kind.value == "review"]
    assert review_steps and all(s.lessons_injected == [] for s in review_steps)
    coding_steps = [s for s in store.list_steps(run.id) if s.kind.value == "coding"]
    assert coding_steps and coding_steps[0].lessons_injected == ["LES-001"]
    store.close()


@pytest.mark.parametrize("skeptic_mode", ["off", "blocking_only"])
def test_round1_weakening_round0_added_test_detected_and_retained(
    tmp_path: Path, skeptic_mode: str
) -> None:
    """Round-1 Auto-Fix weakening a test newly added in Round 0 is flagged & retained in delta."""
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)

    # Round 0 commit: newly adds tests/test_new_feature.py + app/feature.py
    (repo / "app" / "feature.py").write_text("def double(x: int) -> int:\n    return x * 2\n")
    (repo / "tests" / "test_new_feature.py").write_text(
        "from app.feature import double\n\ndef test_double():\n    assert double(3) == 6\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "feat: round 0")
    r0_sha = _git(repo, "rev-parse", "HEAD")

    # Round 1 commit: Auto-Fix weakens assertion in the Round-0-added test!
    (repo / "tests" / "test_new_feature.py").write_text(
        "def test_double():\n    assert True  # weakened\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "fix: round 1 weakens test")
    r1_sha = _git(repo, "rev-parse", "HEAD")

    policy_cfg = BoundaryPolicyConfig(
        allowed_paths_mode=AllowedPathsMode.ADVISORY,
        test_integrity_mode=IntegrityMode.AUDIT,
    )
    sandbox = GitWorktreeSandbox(
        repo,
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=policy_cfg,
    )
    spec = _make_spec("FEAT-262", allowed_paths=["app/"])

    # Cumulative check sees tests/test_new_feature.py only as ADDED (not modified)!
    cum_bc = sandbox.check_path_boundaries(repo, base_sha, spec)
    assert "tests/test_new_feature.py" in cum_bc.added_test_files
    assert "tests/test_new_feature.py" not in cum_bc.modified_or_deleted_test_files

    captured: list[ReviewRequest] = []

    def _review_handler(req: ReviewRequest) -> ReviewResult:
        captured.append(req)
        if req.review_mode == ReviewMode.LEDGER_AUDIT:
            assert req.boundary_check is None
            return ReviewResult(summary="No prior ledger items.", ledger_resolutions=[])
        assert req.review_mode == ReviewMode.DELTA_ATTACK
        assert req.boundary_check is not None
        # Round-1 delta status MUST flag the Round-0-added test as modified_or_deleted!
        assert "tests/test_new_feature.py" in req.boundary_check.modified_or_deleted_test_files
        return ReviewResult(
            summary="Detected weakened assertion in round-1 delta.",
            findings=[
                ReviewFinding(
                    id="tmp-f1",
                    run_id=req.run_id,
                    round_num=req.round_num,
                    severity=FindingSeverity.BLOCKER,
                    category="test_integrity",
                    file_path="tests/test_new_feature.py",
                    line=2,
                    title="Weakened assertion in test_double",
                    detail="Replaced real double(3) == 6 check with assert True.",
                    evidence_trace=(
                        "tests/test_new_feature.py:2 assert True -> hides broken double()."
                    ),
                )
            ],
        )

    reviewer = MockRunner({"FEAT-262": MockScenario(review_handler=_review_handler)})
    skeptic = MockRunner(
        {
            "FEAT-262": MockScenario(
                verifier_verdicts_by_round={
                    1: [
                        FindingVerificationVerdict(
                            finding_id="run-1-converge-r1-f1",
                            confirmed=True,
                            rationale="Confirmed test assertion replaced with assert True.",
                        )
                    ]
                }
            )
        }
    )
    orch = ReviewOrchestrator(
        sandbox=sandbox,
        runner=reviewer,
        skeptic_verifier_runner=skeptic if skeptic_mode != "off" else None,
        policy=ReviewPolicyConfig(
            scope_policy=ReviewScopePolicy.FROZEN_DELTA,
            skeptic_verifier_mode=skeptic_mode,
        ),
    )
    res = orch.execute_review(
        run_id="run-1",
        spec=spec,
        worktree_path=repo,
        base_sha=base_sha,
        head_sha=r1_sha,
        round_num=1,
        diff_text=sandbox.get_diff(repo, base_sha),
        changed_files=cum_bc.changed_files,
        stage="converge",
        prev_head_sha=r0_sha,
        prior_findings=[],
        boundary_check=cum_bc,
    )
    assert not res.passed
    active_blockers = [
        f
        for f in res.findings
        if f.disposition == FindingDisposition.ACTIVE and f.severity.blocks_merge
    ]
    assert len(active_blockers) == 1
    assert active_blockers[0].category == "test_integrity"
    assert active_blockers[0].file_path == "tests/test_new_feature.py"
    assert any(req.review_mode == ReviewMode.DELTA_ATTACK for req in captured)


def test_sharded_boundary_propagation_unicode_binary_deleted_and_dual_anchors(
    tmp_path: Path,
) -> None:
    """Round-0 sharding propagates global signals; Round-1 retains Unicode/binary/deleted/dual."""
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)
    (repo / "tests" / "test_café.py").write_text("def test_cafe():\n    assert 1 == 1\n")
    (repo / "assets").mkdir(parents=True, exist_ok=True)
    (repo / "assets" / "logo.bin").write_bytes(b"\x00\x01\x02\x03PNGDATA")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: seed unicode and binary")
    r0_sha = _git(repo, "rev-parse", "HEAD")

    # Round 1: delete unicode test, modify binary, add conftest + large modules.
    (repo / "tests" / "test_café.py").unlink()
    (repo / "assets" / "logo.bin").write_bytes(b"\x00\x99\x88\x77CHANGED")
    (repo / "tests" / "conftest.py").write_text("SKIP_ALL = True\n")
    (repo / "github" / "workflows").mkdir(parents=True, exist_ok=True)
    (repo / "github" / "workflows" / "ci.yml").write_text("name: typo\n")
    (repo / "pkg_alpha").mkdir(parents=True, exist_ok=True)
    (repo / "pkg_beta").mkdir(parents=True, exist_ok=True)
    (repo / "pkg_alpha" / "mod_a.py").write_text(
        "\n".join(f"A_VAL_{i} = {i}" for i in range(450)) + "\n"
    )
    (repo / "pkg_beta" / "mod_b.py").write_text(
        "\n".join(f"B_VAL_{i} = {i}" for i in range(450)) + "\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "fix: round 1 unicode deletion, binary, conftest, typo root")
    r1_sha = _git(repo, "rev-parse", "HEAD")

    sandbox = GitWorktreeSandbox(
        repo,
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.ADVISORY,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
    )
    spec = _make_spec("FEAT-263", allowed_paths=["app/"])
    bc = sandbox.check_path_boundaries(repo, base_sha, spec)
    assert "tests/conftest.py" in bc.verification_control_files
    assert "github/" in bc.dot_typo_roots

    # 1. Verify Round-0 sharding propagates shard-scoped files + global controls/typos/stats.
    shard_requests: list[ReviewRequest] = []

    def _shard_handler(req: ReviewRequest) -> ReviewResult:
        shard_requests.append(req)
        return ReviewResult(summary="ok", findings=[])

    orch = ReviewOrchestrator(
        sandbox=sandbox,
        runner=MockRunner({"FEAT-263": MockScenario(review_handler=_shard_handler)}),
        policy=ReviewPolicyConfig(
            shard_large_diffs=True,
            shard_diff_threshold_bytes=8192,
            max_inline_diff_bytes=16384,
            max_review_shards=4,
            skeptic_verifier_mode="off",
        ),
    )
    orch.execute_review(
        run_id="run-shard",
        spec=spec,
        worktree_path=repo,
        base_sha=base_sha,
        head_sha=r1_sha,
        round_num=0,
        diff_text=sandbox.get_diff(repo, base_sha),
        changed_files=bc.changed_files,
        boundary_check=bc,
    )
    assert len(shard_requests) >= 2
    for req in shard_requests:
        assert req.boundary_check is not None
        assert "tests/conftest.py" in req.boundary_check.verification_control_files
        assert "github/" in req.boundary_check.dot_typo_roots
        assert req.boundary_check.diff_stats == bc.diff_stats

    # 2. Verify enforce_frozen_delta_scope retains Unicode deleted, binary, and dual-anchor!
    delta_diff, delta_files = sandbox.get_diff_between(repo, r0_sha, r1_sha)
    assert "tests/test_café.py" in delta_files
    assert "assets/logo.bin" in delta_files

    findings = [
        ReviewFinding(
            id="f-uni",
            run_id="r",
            round_num=1,
            severity=FindingSeverity.BLOCKER,
            category="test_integrity",
            file_path="tests/test_café.py",
            line=1,
            title="Deleted unicode test",
            detail="Deleted test_café.py without replacement.",
            evidence_trace="tests/test_café.py:1 deleted in delta.",
        ),
        ReviewFinding(
            id="f-bin",
            run_id="r",
            round_num=1,
            severity=FindingSeverity.MAJOR,
            category="scope_drift",
            file_path="assets/logo.bin",
            line=1,
            title="Unrelated binary asset mutation",
            detail="Mutated unrelated binary asset outside allowed_paths.",
            evidence_trace="assets/logo.bin:1 binary diff outside scope.",
        ),
        ReviewFinding(
            id="f-dual",
            run_id="r",
            round_num=1,
            severity=FindingSeverity.BLOCKER,
            category="test_integrity",
            file_path="tests/test_core.py",
            line=3,
            title="conftest change compromises untouched test_core.py",
            detail="New conftest SKIP_ALL affects untouched test_core.py.",
            evidence_trace="tests/conftest.py:1 SKIP_ALL -> tests/test_core.py:3 bypassed.",
            changed_anchor=CodeAnchor(
                side="head",
                file_path="tests/conftest.py",
                start_line=1,
                end_line=1,
                quote="SKIP_ALL = True",
            ),
            impact_anchor=CodeAnchor(
                side="head",
                file_path="tests/test_core.py",
                start_line=3,
                end_line=4,
                quote="def test_compute():\n    assert compute(1) == 2",
            ),
        ),
    ]
    scoped = enforce_frozen_delta_scope(
        findings,
        ledger=[],
        delta_changed_files=delta_files,
        require_evidence_trace=True,
        review_mode=ReviewMode.DELTA_ATTACK,
        sandbox=sandbox,
        worktree_path=repo,
        head_sha=r1_sha,
        prev_head_sha=r0_sha,
        delta_diff_text=delta_diff,
    )
    assert all(
        f.disposition == FindingDisposition.ACTIVE and f.severity.blocks_merge for f in scoped
    )

    # 3. Preserve backward-compatible signatures & extract_diff_slice_for_findings.
    sig_merge = inspect.signature(merge_and_dedupe_shard_findings)
    assert {"shard_results", "run_id", "round_num"} <= set(sig_merge.parameters)
    sig_ev = inspect.signature(enforce_evidence_requirement)
    assert list(sig_ev.parameters) == ["findings"]
    sliced_diff, sliced_files = extract_diff_slice_for_findings(
        delta_diff,
        findings,
        fallback_changed_files=delta_files,
        sandbox=sandbox,
        worktree_path=repo,
        head_sha=r1_sha,
        base_sha=base_sha,
        prev_head_sha=r0_sha,
    )
    assert "tests/test_core.py" in sliced_files
    assert "def test_compute" in sliced_diff


def test_modern_scaffold_defaults_and_existing_config_preserved(tmp_path: Path) -> None:
    """New repos/workspaces get advisory/audit + [.github/, .forgecruise/]; existing untouched."""
    single_root = tmp_path / "single"
    res = init_single_repo(single_root, project_name="modern-app", pr_template=True)
    assert res["ok"] is True
    assert res["pr_template_created"] is True
    assert (single_root / ".github" / "pull_request_template.md").is_file()

    cfg = load_config(single_root)
    assert cfg.protected_paths == [".github/", ".forgecruise/"]
    assert cfg.boundary_policy.allowed_paths_mode == AllowedPathsMode.ADVISORY
    assert cfg.boundary_policy.test_integrity_mode == IntegrityMode.AUDIT

    # Existing config remains fail-closed (HARD) and untouched on re-init.
    legacy_root = tmp_path / "legacy"
    legacy_root.mkdir()
    save_config(
        legacy_root,
        ProjectConfig(
            project_name="legacy-app",
            protected_paths=[".github/", "tests/"],
            boundary_policy=BoundaryPolicyConfig(allowed_paths_mode=AllowedPathsMode.HARD),
        ),
    )
    init_single_repo(legacy_root)
    reloaded = load_config(legacy_root)
    assert reloaded.protected_paths == [".github/", "tests/"]
    assert reloaded.boundary_policy.allowed_paths_mode == AllowedPathsMode.HARD

    # Newly scaffolded multi-project workspace uses modern defaults.
    ws_root = tmp_path / "ws"
    _ws_res, ws_cfg = init_workspace(ws_root)
    assert ws_cfg.protected_paths == [".github/", ".forgecruise/"]
    assert ws_cfg.boundary_policy.allowed_paths_mode == AllowedPathsMode.ADVISORY
    assert ws_cfg.boundary_policy.test_integrity_mode == IntegrityMode.AUDIT
    reloaded_ws = load_workspace_config(ws_root)
    assert reloaded_ws.boundary_policy.allowed_paths_mode == AllowedPathsMode.ADVISORY


def test_harness_diagnostics_templates_and_no_duplicate_counters() -> None:
    """Harness diagnostics adds test_integrity, scope_drift, and approve-boundary hints."""
    runs = [
        RunRecord(
            id="run-001",
            spec_id="FEAT-100",
            phase=RunPhase.NEEDS_HUMAN,
            branch_name="fc/FEAT-100-x",
            target_branch="main",
            needs_human_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
            status_reason="Touched protected_paths without authorization: .github/workflows/ci.yml",
        ),
        RunRecord(
            id="run-002",
            spec_id="FEAT-101",
            phase=RunPhase.MERGED,
            branch_name="fc/FEAT-101-y",
            target_branch="main",
            autofix_round=1,
        ),
    ]
    findings = [
        ReviewFinding(
            id="f1",
            run_id="run-002",
            round_num=0,
            severity=FindingSeverity.BLOCKER,
            category="test_integrity",
            title="Weakened assertion in test_core.py",
            detail="Replaced equality assertion with truthiness check.",
        ),
        ReviewFinding(
            id="f2",
            run_id="run-002",
            round_num=0,
            severity=FindingSeverity.MAJOR,
            category="scope_drift",
            title="Unrelated refactor outside allowed_paths",
            detail="Refactored unrelated module.",
        ),
        ReviewFinding(
            id="f3",
            run_id="run-001",
            round_num=0,
            severity=FindingSeverity.MAJOR,
            category="scope_drift",
            title="Dot-omission typo directory github/",
            detail="Created github/workflows/ci.yml instead of .github/workflows/ci.yml.",
        ),
    ]
    snap = build_harness_snapshot(runs=runs, findings=findings, lessons=[])
    cluster_keys = {c.cluster_key: c.count for c in snap.clusters}
    assert cluster_keys == {
        "gate:path_boundary_violation": 1,
        "review:test_integrity": 1,
        "review:scope_drift": 2,
    }
    by_cat = {s.category: s for s in snap.suggestions}
    assert "boundary" in by_cat
    assert "run approve-boundary" in by_cat["boundary"].action_hint
    assert "test_integrity" in by_cat
    assert "conftest.py" in by_cat["test_integrity"].action_hint
    assert "scope_drift" in by_cat
    assert "dot-omission" in by_cat["scope_drift"].action_hint


def test_projections_owner_host_approve_boundary_vs_remote_indicator() -> None:
    """Projections emit approve-boundary ONLY for local waivable pauses, remote note otherwise."""
    spec = _make_spec("FEAT-264")
    sha = "a" * 40
    waivable_bc = PathBoundaryCheck(
        passed=False,
        changed_files=[".github/workflows/ci.yml"],
        unauthorized_protected=[".github/workflows/ci.yml"],
        reason="Touched protected_paths without authorization: .github/workflows/ci.yml",
    )
    assert waivable_bc.waivable is True
    local_run = RunRecord(
        id="run-001",
        spec_id=spec.id,
        phase=RunPhase.NEEDS_HUMAN,
        branch_name="fc/FEAT-264-x",
        target_branch="main",
        head_sha=sha,
        executor_host="host-a",
        needs_human_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
        status_reason=waivable_bc.reason,
        boundary_check=waivable_bc,
    )
    env = HandoffEnvelope(
        project_id="demo",
        spec_id=spec.id,
        spec_sha=compute_spec_sha(spec),
        executor_host="host-a",
        stage=HandoffStage.DISPATCH,
        state=HandoffState.NEEDS_HUMAN,
        gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
        head_sha=sha,
        reason=waivable_bc.reason,
    )

    # Local owner host sees approve-boundary with --run-id, --sha, and --project.
    local_views = project_spec_views(
        [spec],
        latest_runs_by_spec={spec.id: local_run},
        run_counts_by_spec={spec.id: 1},
        spec_updated_by_id={},
        cli_project_flag=" --project demo",
        handoff_envelopes={spec.id: env},
        local_host_id="host-a",
        handoff_mode="git_state",
    )
    assert local_views[0].suggested_cli == (
        f"forgecruise run approve-boundary FEAT-264 --run-id run-001 --sha {sha} --project demo"
    )

    # Remote host viewing host-a pause sees clear remote-host indicator, NOT approve-boundary.
    remote_views = project_spec_views(
        [spec],
        latest_runs_by_spec={},
        run_counts_by_spec={},
        spec_updated_by_id={},
        cli_project_flag=" --project demo",
        handoff_envelopes={spec.id: env},
        local_host_id="host-b",
        handoff_mode="git_state",
    )
    assert remote_views[0].suggested_cli is not None
    assert "approve-boundary" not in remote_views[0].suggested_cli
    assert "host-a" in remote_views[0].suggested_cli


def test_advisory_concurrency_overlap_orca_retention_and_fingerprint_invalidation(
    tmp_path: Path,
) -> None:
    """authorized_protected_paths defers overlap; Orca non-retention & policy tightening work."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.ensure_dirs()
    spec_a = spec_store.create_spec(
        spec_id="FEAT-265",
        kind=SpecKind.FIX,
        slug="overlap-a",
        title="Overlap A",
        spec_review=False,
        allowed_paths=["app/a/"],
        authorized_protected_paths=[".github/workflows/ci.yml"],
    )
    spec_b = spec_store.create_spec(
        spec_id="FEAT-266",
        kind=SpecKind.FIX,
        slug="overlap-b",
        title="Overlap B",
        spec_review=False,
        allowed_paths=["app/b/"],
        authorized_protected_paths=[".github/workflows/ci.yml"],
    )
    spec_c = spec_store.create_spec(
        spec_id="FEAT-267",
        kind=SpecKind.FIX,
        slug="overlap-c",
        title="Overlap C",
        spec_review=False,
        allowed_paths=["app/c/"],
    )
    for sp in (spec_a, spec_b, spec_c):
        spec_store.set_status(sp.id, SpecStatus.READY)

    store = RuntimeStore(repo / ".forgecruise" / "state" / "runtime.db")
    cfg = ProjectConfig(
        project_name="demo",
        default_branch="main",
        sandbox=SandboxKind.ORCA,
        orca=OrcaConfig(keep_worktree_on_needs_human=False),
        path_overlap_policy=PathOverlapPolicy.DEFER,
        boundary_policy=BoundaryPolicyConfig(allowed_paths_mode=AllowedPathsMode.ADVISORY),
    )
    sandbox = GitWorktreeSandbox(
        repo, protected_paths=cfg.protected_paths, boundary_policy=cfg.boundary_policy
    )
    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=MockRunner(),
        host=LocalGitAdapter(repo, store),
    )

    # 1. authorized_protected_paths overlap defers spec_b behind spec_a, not spec_c.
    assert find_path_overlap_conflict(engine.runtime, spec_b, [spec_a]) == "FEAT-265"
    assert find_path_overlap_conflict(engine.runtime, spec_c, [spec_a]) is None

    # 2. Orca keep_worktree_on_needs_human=False records WORKTREE_NOT_RETAINED (waivable=False).
    run = RunRecord(
        id="run-001",
        spec_id=spec_a.id,
        phase=RunPhase.CODING,
        branch_name="fc/FEAT-265-x",
        target_branch="main",
        head_sha="a" * 40,
    )
    store.create_run(run)
    bc = PathBoundaryCheck(
        passed=False,
        changed_files=[".github/workflows/ci.yml"],
        unauthorized_protected=[".github/workflows/ci.yml"],
        reason="Unauthorized protected path",
    )
    assert bc.waivable is True
    paused = engine.runtime.pause_path(spec_a, run, bc.reason, boundary_check=bc)
    assert paused.boundary_check is not None
    assert paused.boundary_check.waivable is False
    assert BoundaryNonWaivableReason.WORKTREE_NOT_RETAINED in (
        paused.boundary_check.nonwaivable_reasons
    )
    assert paused.suggested_cli is not None
    assert "run retry" in paused.suggested_cli

    # 3. Tightening boundary_policy invalidates verification_fingerprint().
    fp_advisory = engine.runtime.verification_fingerprint(spec_a, "b" * 40)
    engine.runtime.config = cfg.model_copy(
        update={"boundary_policy": BoundaryPolicyConfig(allowed_paths_mode=AllowedPathsMode.HARD)}
    )
    fp_hard = engine.runtime.verification_fingerprint(spec_a, "b" * 40)
    assert fp_advisory != fp_hard

    # 4. SpecImmutabilityGuard detects tampering and restore failure cleanly.
    guard = SpecImmutabilityGuard(spec_store, spec_a)
    spec_path = spec_store.resolve_spec_path(spec_a)
    spec_path.write_text("tampered content\n", encoding="utf-8")
    detailed = guard.check_and_restore_detailed()
    assert detailed is not None
    assert detailed[1] == BoundaryNonWaivableReason.SPEC_TAMPERED
    assert spec_path.read_bytes() == guard.original_bytes
    store.close()
