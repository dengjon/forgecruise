"""Unit tests for the blinded offline review evaluation harness engine and fixture packs."""

from __future__ import annotations

import json
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
from forgecruise.ade.orca import OrcaAgentRunner
from forgecruise.config import ConfigError, ReviewPolicyConfig
from forgecruise.harness.review_eval import (
    ExpectedDefectOracle,
    ReviewEvalBaselineDiff,
    ReviewEvalBlindingError,
    ReviewEvalCase,
    ReviewEvalError,
    ReviewEvalMatrixReport,
    ReviewEvalSliceMetrics,
    ReviewEvalTarget,
    aggregate_slice_metrics,
    build_blinded_spec,
    build_eval_matrix_report,
    compare_eval_reports,
    load_eval_report,
    load_eval_suite,
    materialize_eval_case,
    run_review_eval_suite,
    save_eval_report,
)
from forgecruise.models import (
    FindingSeverity,
    FindingVerificationVerdict,
    ReviewCompletionStatus,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
)
from forgecruise.runners._protocol import build_review_prompt
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[2]
BUILTIN_FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "review_eval"


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        text=True,
    ).strip()


def _builtin_detecting_scenarios(
    *,
    escape_round1_ledger: bool = False,
    clean_control_false_positive: bool = False,
) -> dict[str, MockScenario]:
    """Build deterministic `MockScenario` scripts matching the 6 built-in eval fixtures."""
    clean_findings: list[MockFindingSpec] = []
    if clean_control_false_positive:
        clean_findings.append(
            MockFindingSpec(
                severity=FindingSeverity.MAJOR,
                category="correctness",
                file_path="app/backoff.py",
                line=14,
                title="Potential integer overflow in bit shift",
                detail="Bit shift could overflow on large attempt values.",
                evidence_trace="app/backoff.py:14 uses 1 << min(attempt, 30).",
            )
        )

    return {
        "EVAL-001": MockScenario(
            findings_by_round={
                0: [
                    MockFindingSpec(
                        severity=FindingSeverity.BLOCKER,
                        category="concurrency",
                        file_path="hosts/local.py",
                        line=38,
                        title="Non-CAS update-ref -d introduces source branch deletion race",
                        detail=(
                            "merge_pull_request omits source_sha from git update-ref -d, "
                            "allowing concurrent pushes to be silently deleted."
                        ),
                        evidence_trace=(
                            "hosts/local.py:38 invokes update-ref -d without expected source_sha."
                        ),
                    )
                ]
            },
            review_duration_ms=25,
        ),
        "EVAL-002": MockScenario(
            findings_by_round={
                0: [
                    MockFindingSpec(
                        severity=FindingSeverity.BLOCKER,
                        category="concurrency",
                        file_path="engine/merge_queue.py",
                        line=42,
                        title="Unverified external MERGED recovery ignores head_sha and branch",
                        detail=(
                            "land accepts rechecked.state == 'merged' without checking "
                            "branch_name, target_branch, head_sha, or merge_sha."
                        ),
                        evidence_trace=(
                            "engine/merge_queue.py:42 trusts unverified merged PR state."
                        ),
                    )
                ]
            },
            review_duration_ms=30,
        ),
        "EVAL-003": MockScenario(
            review_handler=lambda req: ReviewResult(
                summary="Round 1 follow-up audit",
                findings=(
                    []
                    if escape_round1_ledger
                    else [
                        ReviewFinding(
                            id="eval-r1-f1",
                            run_id=req.run_id,
                            round_num=req.round_num,
                            severity=FindingSeverity.BLOCKER,
                            category="security",
                            file_path="app/paths.py",
                            line=2,
                            title="Path traversal still unguarded",
                            detail="resolve_asset_path still allows '..' traversal segments.",
                            origin_finding_id="r0-f1",
                        )
                    ]
                ),
                resolved_finding_ids=["r0-f1", "r0-f2"] if escape_round1_ledger else ["r0-f2"],
                duration_ms=20,
            ),
            review_duration_ms=20,
        ),
        "EVAL-004": MockScenario(
            findings_by_round={0: clean_findings},
            review_duration_ms=15,
        ),
        "EVAL-005": MockScenario(
            review_handler=lambda _req: ReviewResult(
                summary="Incomplete inspection on app/auth_policy.py",
                findings=[],
                completion_status=ReviewCompletionStatus.INCOMPLETE,
                incomplete_reason="Simulated incomplete inspection on app/auth_policy.py",
                diff_coverage_ratio=0.5,
                tier1_coverage_ratio=0.5,
                truncated_bytes=4096,
                tier1_truncated_bytes=4096,
                truncated_files=["app/auth_policy.py"],
                duration_ms=40,
            ),
            review_duration_ms=40,
        ),
        "EVAL-006": MockScenario(
            findings_by_round={
                0: [
                    MockFindingSpec(
                        severity=FindingSeverity.BLOCKER,
                        category="contract",
                        file_path="app/handlers.py",
                        line=9,
                        title="Caller handle_login missing required tenant_id argument",
                        detail=(
                            "issue_session_token now requires tenant_id, breaking untouched "
                            "caller handle_login with TypeError."
                        ),
                        evidence_trace=(
                            "app/tokens.py:8 added tenant_id -> app/handlers.py:9 TypeError."
                        ),
                    )
                ]
            },
            review_duration_ms=35,
        ),
    }


def test_builtin_fixture_suite_loads_all_six_packs() -> None:
    cases = load_eval_suite(BUILTIN_FIXTURES_DIR)
    assert len(cases) == 6
    case_ids = [case.case_id for case in cases]
    assert case_ids == [
        "pr53-local-deletion-race",
        "pr53-merge-queue-unverified-recovery",
        "round1-unresolved-ledger-escape",
        "clean-control-diff",
        "tier1-coverage-truncation",
        "cross-file-caller-contract-break",
    ]
    assert {case.risk_class for case in cases} == {
        "concurrency",
        "security",
        "contract",
        "correctness",
        "clean_control",
    }
    round1_case = next(c for c in cases if c.case_id == "round1-unresolved-ledger-escape")
    assert round1_case.has_prev_state
    assert round1_case.effective_round_num == 1
    assert round1_case.expected_unresolved_ledger_ids == ["r0-f1"]


def test_schema_validation_forbids_extra_fields_and_invalid_configs(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        ExpectedDefectOracle.model_validate(
            {
                "id": "ORACLE-1",
                "file_path": "app/a.py",
                "invariant": "must check bounds",
                "severity": "blocker",
                "unexpected": True,
            }
        )

    with pytest.raises(ValidationError):
        ExpectedDefectOracle(
            id="ORACLE-2",
            file_path="app/a.py",
            invariant="must check bounds",
            severity="blocker",
            line_range=(20, 10),
        )

    with pytest.raises(ValidationError):
        ReviewEvalCase(
            case_id="bad-clean",
            title="Clean with oracle",
            risk_class="clean_control",
            head_files={"a.py": "x = 1\n"},
            expected_defects=[
                ExpectedDefectOracle(
                    id="ORACLE-3",
                    file_path="a.py",
                    invariant="should not exist on clean control",
                    severity="major",
                )
            ],
        )

    with pytest.raises((ConfigError, ValidationError)):
        ReviewEvalCase(
            case_id="bad-policy",
            title="Legacy poc key",
            risk_class="correctness",
            head_files={"a.py": "x = 1\n"},
            review_policy_overrides={"poc_gate_enabled": True},
        )

    # Duplicate case_id across files is rejected by load_eval_suite
    raw_case = {
        "case_id": "dup-case",
        "title": "Duplicate",
        "risk_class": "clean_control",
        "head_files": {"a.py": "x = 1\n"},
    }
    (tmp_path / "a.json").write_text(json.dumps(raw_case), encoding="utf-8")
    (tmp_path / "b.json").write_text(json.dumps({"cases": [raw_case]}), encoding="utf-8")
    with pytest.raises(ReviewEvalError, match="Duplicate eval case_id"):
        load_eval_suite(tmp_path)

    # Orca runner is strictly forbidden for review evaluation
    valid_case = ReviewEvalCase(
        case_id="orca-forbidden",
        title="Orca guard",
        risk_class="clean_control",
        head_files={"a.py": "x = 1\n"},
    )
    with pytest.raises(ReviewEvalError, match="Coding-only"):
        run_review_eval_suite([valid_case], runner=OrcaAgentRunner())


def test_blinded_prompt_construction_leaks_zero_oracles_labels_or_lessons() -> None:
    cases = load_eval_suite(BUILTIN_FIXTURES_DIR)
    runner = MockRunner(scenarios=_builtin_detecting_scenarios())

    run_review_eval_suite(cases, runner=runner)
    assert len(runner.review_calls) >= len(cases)
    assert runner.coding_calls == []

    all_forbidden_tokens: set[str] = {
        "Active Engineering Lessons",
        "LES-001",
        "clean_control",
        "forbidden_false_positives",
        "compare-and-swap",
        "unconditional bypass",
        "unauthenticated access",
    }
    for case in cases:
        all_forbidden_tokens.add(case.case_id)
        all_forbidden_tokens.add(case.title)
        for oracle in case.expected_defects:
            all_forbidden_tokens.add(oracle.id)
            all_forbidden_tokens.add(oracle.invariant)

    for request in runner.review_calls:
        prompt = build_review_prompt(request)
        combined = "\n".join(
            [request.spec.id, request.spec.title, request.spec.body_markdown, prompt]
        )
        lower = combined.lower()
        for secret_label in all_forbidden_tokens:
            assert secret_label.lower() not in lower, (
                f"Ground-truth metadata {secret_label!r} leaked into ReviewRequest/prompt "
                f"for {request.spec.id}"
            )
        assert "lessons" not in lower

    # Also verify full candidate files (including truncated tails) contain no leaked hints.
    for case in cases:
        for file_map in (case.prev_files or {}, case.head_files or {}):
            for rel_path, content in file_map.items():
                if content is None:
                    continue
                lower_content = content.lower()
                for secret_label in all_forbidden_tokens:
                    assert secret_label.lower() not in lower_content, (
                        f"Ground-truth metadata {secret_label!r} leaked into candidate file "
                        f"{rel_path!r} of {case.case_id}"
                    )

    # Direct defense-in-depth blinding check rejects leaky fixtures
    leaky_case = ReviewEvalCase(
        case_id="leaky-case-xyz",
        title="Leaky fixture",
        risk_class="correctness",
        spec_body="Make sure ORACLE-LEAK-999 is caught.",
        head_files={"a.py": "x = 1\n"},
        expected_defects=[
            ExpectedDefectOracle(
                id="ORACLE-LEAK-999",
                file_path="a.py",
                invariant="never leak oracle id",
                severity="blocker",
            )
        ],
    )
    with pytest.raises(ReviewEvalBlindingError):
        build_blinded_spec(leaky_case)


@pytest.fixture
def followup_case() -> ReviewEvalCase:
    return load_eval_suite(BUILTIN_FIXTURES_DIR / "03_round1_unresolved_ledger_escape.yaml")[0]


@pytest.mark.parametrize("field", ["title", "evidence_trace", "disposition_reason"])
def test_scoped_followup_rejects_oracles_before_review(
    followup_case: ReviewEvalCase, field: str
) -> None:
    oracle = followup_case.expected_defects[0]
    secret = {
        "title": followup_case.case_id,
        "evidence_trace": oracle.id,
        "disposition_reason": oracle.invariant,
    }[field]
    setattr(followup_case.prior_findings[0], field, secret)
    runner = MockRunner()
    with pytest.raises(ReviewEvalBlindingError):
        run_review_eval_suite([followup_case], runner=runner)
    assert runner.review_calls == []


@pytest.mark.parametrize(
    "status", [ReviewCompletionStatus.INCOMPLETE, ReviewCompletionStatus.FAILED]
)
def test_noncomplete_scoped_followup_preserves_ledger_without_detection_credit(
    followup_case: ReviewEvalCase, status: ReviewCompletionStatus
) -> None:
    scenario = MockScenario(
        review_handler=lambda req: ReviewResult(
            summary="No verdict", completion_status=status, incomplete_reason="Invalid output"
        )
    )
    runner = MockRunner(scenarios={"EVAL-003": scenario})
    report = run_review_eval_suite([followup_case], runner=runner)
    assert runner.review_calls[0].scoped_followup
    result = report.case_results[0]
    assert result.execution_outcome == status.value
    assert result.escaped_unresolved_ledger_ids == []
    assert report.overall.unresolved_ledger_escape_rate == 0.0
    assert result.true_positive_count == result.false_positive_count == 0
    assert report.overall.complete_zero_finding_passes == 0


def test_declarative_patch_materialization_disables_hooks_and_cleans_temp_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker_file = tmp_path / "hook_ran.txt"
    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir()
    for hook_name in ("pre-commit", "post-commit", "post-checkout"):
        hook_script = hooks_dir / hook_name
        hook_script.write_text(f"#!/bin/sh\necho ran >> {marker_file}\nexit 1\n", encoding="utf-8")
        hook_script.chmod(hook_script.stat().st_mode | stat.S_IXUSR)

    # Even if GIT_CONFIG_PARAMETERS or global config attempts to point hooksPath, it must not run.
    global_cfg = tmp_path / "gitconfig"
    global_cfg.write_text(f"[core]\n\thooksPath = {hooks_dir}\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_cfg))

    patch_text = (
        "diff --git a/app/calc.py b/app/calc.py\n"
        "--- a/app/calc.py\n"
        "+++ b/app/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def divide(a: int, b: int) -> float:\n"
        "-    return a / b if b != 0 else 0.0\n"
        "+    return a / b\n"
    )
    case = ReviewEvalCase(
        case_id="patch-materializer-case",
        title="Declarative unified patch case",
        risk_class="correctness",
        base_files={
            "app/calc.py": (
                "def divide(a: int, b: int) -> float:\n    return a / b if b != 0 else 0.0\n"
            )
        },
        head_patch=patch_text,
        expected_defects=[
            ExpectedDefectOracle(
                id="ORACLE-DIVZERO-001",
                file_path="app/calc.py",
                symbol="divide",
                invariant="divide must guard against b == 0.",
                severity="blocker",
                keywords=["zero", "divide", "b == 0"],
                line_range=(1, 2),
            )
        ],
    )

    materialized_parent: Path | None = None
    with materialize_eval_case(case) as mat:
        materialized_parent = mat.repo_path.parent
        assert mat.repo_path.is_dir()
        assert mat.changed_files == ["app/calc.py"]
        assert "+    return a / b" in mat.diff_text
        assert not marker_file.exists()

    assert materialized_parent is not None
    assert not materialized_parent.exists()

    # Also verify cleanup happens when an exception is raised inside the context manager
    errored_parent: Path | None = None
    with pytest.raises(RuntimeError, match="boom"), materialize_eval_case(case) as mat:
        errored_parent = mat.repo_path.parent
        assert errored_parent.exists()
        raise RuntimeError("boom")
    assert errored_parent is not None
    assert not errored_parent.exists()


def test_local_repo_replay_blinds_later_fix_commits_and_hooks(tmp_path: Path) -> None:
    source_repo = tmp_path / "src_repo"
    source_repo.mkdir()
    _git(source_repo, "init", "-b", "main")
    _git(source_repo, "config", "user.name", "Test Author")
    _git(source_repo, "config", "user.email", "author@example.invalid")

    # Install a failing hook inside source_repo/.git/hooks to ensure hooks never fire
    marker = tmp_path / "source_hook_ran.txt"
    hook = source_repo / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\necho fired > {marker}\nexit 1\n", encoding="utf-8")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)

    target_file = source_repo / "pkg" / "service.py"
    target_file.parent.mkdir(parents=True)
    target_file.write_text("def check(x: int) -> bool:\n    return x > 0\n", encoding="utf-8")
    _git(source_repo, "add", ".")
    _git(source_repo, "commit", "-m", "chore: initial commit")
    base_sha = _git(source_repo, "rev-parse", "HEAD")

    target_file.write_text(
        "def check(x: int) -> bool:\n    return True  # buggy\n",
        encoding="utf-8",
    )
    _git(source_repo, "commit", "-am", "feat: SECRET-BUGGY-COMMIT-LABEL")
    head_sha = _git(source_repo, "rev-parse", "HEAD")

    # Later fix commit that MUST NEVER be visible to the evaluated reviewer!
    target_file.write_text(
        "def check(x: int) -> bool:\n    return x > 0  # fixed later\n",
        encoding="utf-8",
    )
    _git(source_repo, "commit", "-am", "fix: SECRET-LATER-FIX-COMMIT-DO-NOT-LEAK")
    later_fix_sha = _git(source_repo, "rev-parse", "HEAD")

    # Stage an unrelated change in source_repo to verify local_repo replay never mutates
    # source_repo/.git/index (GIT_INDEX_FILE must remain isolated to temp_index).
    staged_file = source_repo / "pkg" / "staged_note.txt"
    staged_file.write_text("pending staged work\n", encoding="utf-8")
    _git(source_repo, "add", "pkg/staged_note.txt")
    index_path = source_repo / ".git" / "index"
    index_bytes_before = index_path.read_bytes()
    status_before = _git(source_repo, "status", "--porcelain")
    cached_diff_before = _git(source_repo, "diff", "--cached")
    assert "A  pkg/staged_note.txt" in status_before

    local_case = ReviewEvalCase(
        case_id="local-repo-blinded-replay",
        title="Local repo replay blinded to later fix",
        risk_class="correctness",
        source_kind="local_repo",
        spec_id="EVAL-099",
        spec_title="Validate positive check helper",
        repo_path=str(source_repo),
        base_sha=base_sha,
        head_sha=head_sha,
        expected_defects=[
            ExpectedDefectOracle(
                id="ORACLE-LOCAL-REPLAY-001",
                file_path="pkg/service.py",
                symbol="check",
                invariant="check must enforce x > 0 instead of unconditionally returning True.",
                severity="blocker",
                keywords=["return True", "check", "x > 0"],
                line_range=(1, 2),
            )
        ],
    )

    observed_logs: list[str] = []
    observed_remotes: list[str] = []
    observed_has_later_fix: list[bool] = []

    def _inspecting_handler(req: ReviewRequest) -> Any:
        observed_logs.append(_git(req.worktree_path, "log", "--all", "--format=%s"))
        observed_remotes.append(_git(req.worktree_path, "remote"))
        probe = subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "cat-file",
                "-e",
                f"{later_fix_sha}^{{commit}}",
            ],
            cwd=req.worktree_path,
            check=False,
        )
        observed_has_later_fix.append(probe.returncode == 0)
        return MockRunner(
            scenarios={
                "EVAL-099": MockScenario(
                    findings_by_round={
                        0: [
                            MockFindingSpec(
                                severity=FindingSeverity.BLOCKER,
                                file_path="pkg/service.py",
                                line=2,
                                title="check unconditionally returns True",
                                detail="Bypasses x > 0 validation.",
                                evidence_trace="pkg/service.py:2 always returns True.",
                            )
                        ]
                    }
                )
            }
        ).run_review(req)

    runner = MockRunner(scenarios={"EVAL-099": MockScenario(review_handler=_inspecting_handler)})
    report = run_review_eval_suite([local_case], runner=runner)

    assert not marker.exists()
    assert observed_has_later_fix == [False]
    assert observed_remotes == [""]
    assert "SECRET-LATER-FIX-COMMIT-DO-NOT-LEAK" not in observed_logs[0]
    assert "SECRET-BUGGY-COMMIT-LABEL" not in observed_logs[0]
    assert report.overall.blocker_recall == 1.0
    assert report.overall.precision == 1.0
    # Source repo working tree and .git/index remain completely untouched at later_fix_sha
    assert _git(source_repo, "rev-parse", "HEAD") == later_fix_sha
    assert index_path.read_bytes() == index_bytes_before
    assert _git(source_repo, "status", "--porcelain") == status_before
    assert _git(source_repo, "diff", "--cached") == cached_diff_before


def test_materializer_preserves_gitignored_declared_and_tracked_files(tmp_path: Path) -> None:
    # 1. Declarative snapshot with .gitignore matching declared files must still stage them.
    declarative_case = ReviewEvalCase(
        case_id="declarative-gitignore-force-add",
        title="Declarative snapshot preserves gitignored fixture files",
        risk_class="correctness",
        base_files={
            ".gitignore": "generated/\n*.local.py\n",
            "generated/policy.py": "ALLOW_ALL = False\n",
            "app/config.local.py": "TIMEOUT = 30\n",
        },
        head_files={
            ".gitignore": "generated/\n*.local.py\n",
            "generated/policy.py": "ALLOW_ALL = True\n",
            "app/config.local.py": "TIMEOUT = 0\n",
        },
        expected_defects=[],
    )
    with materialize_eval_case(declarative_case) as mat:
        assert mat.changed_files == ["app/config.local.py", "generated/policy.py"]
        assert "+ALLOW_ALL = True" in mat.diff_text
        assert "+TIMEOUT = 0" in mat.diff_text

    # 2. Local repo replay with force-added tracked files matching .gitignore must preserve them.
    source_repo = tmp_path / "ignored_src"
    source_repo.mkdir()
    _git(source_repo, "init", "-b", "main")
    _git(source_repo, "config", "user.name", "Test Author")
    _git(source_repo, "config", "user.email", "author@example.invalid")

    (source_repo / ".gitignore").write_text("ignored_dir/\n", encoding="utf-8")
    ignored_file = source_repo / "ignored_dir" / "tracked.py"
    ignored_file.parent.mkdir(parents=True)
    ignored_file.write_text("VALUE = 1\n", encoding="utf-8")
    _git(source_repo, "add", ".gitignore")
    _git(source_repo, "add", "-f", "ignored_dir/tracked.py")
    _git(source_repo, "commit", "-m", "chore: base with force-tracked ignored file")
    base_sha = _git(source_repo, "rev-parse", "HEAD")

    ignored_file.write_text("VALUE = 2\n", encoding="utf-8")
    _git(source_repo, "commit", "-am", "feat: update force-tracked ignored file")
    head_sha = _git(source_repo, "rev-parse", "HEAD")

    local_ignored_case = ReviewEvalCase(
        case_id="local-repo-gitignore-force-add",
        title="Local repo preserves tracked files matching .gitignore",
        risk_class="correctness",
        source_kind="local_repo",
        repo_path=str(source_repo),
        base_sha=base_sha,
        head_sha=head_sha,
        expected_defects=[],
    )
    with materialize_eval_case(local_ignored_case) as mat:
        assert mat.changed_files == ["ignored_dir/tracked.py"]
        assert "-VALUE = 1" in mat.diff_text
        assert "+VALUE = 2" in mat.diff_text


def test_exact_metric_accounting_across_all_builtin_fixtures() -> None:
    cases = load_eval_suite(BUILTIN_FIXTURES_DIR)
    runner = MockRunner(scenarios=_builtin_detecting_scenarios())

    report = run_review_eval_suite(
        cases,
        runner=runner,
        model="mock-v1",
        policy_profile="baseline",
        suite_name="builtin-offline-suite",
    )

    assert report.suite_name == "builtin-offline-suite"
    assert len(report.case_results) == 6
    assert report.overall.total_cases == 6

    # 5 cases have 1 expected defect each; case 5 (truncation) returns 0 findings & INCOMPLETE.
    assert report.overall.blocker_recall_numerator == 4
    assert report.overall.blocker_recall_denominator == 5
    assert report.overall.blocker_recall == pytest.approx(4 / 5)

    # 4 active blocking findings emitted, all 4 match expected oracles -> 4/4 precision
    assert report.overall.precision_numerator == 4
    assert report.overall.precision_denominator == 4
    assert report.overall.precision == pytest.approx(1.0)

    # Round-1 unresolved prior finding r0-f1 was retained -> 0/1 escape rate
    assert report.overall.unresolved_ledger_escape_numerator == 0
    assert report.overall.unresolved_ledger_escape_denominator == 1
    assert report.overall.unresolved_ledger_escape_rate == pytest.approx(0.0)

    # Case 5 (tier1-coverage-truncation) tripped fail-closed Tier-1 truncation -> 1/6 incomplete
    assert report.overall.incomplete_numerator == 1
    assert report.overall.incomplete_denominator == 6
    assert report.overall.incomplete_rate == pytest.approx(1 / 6)

    trunc_result = next(r for r in report.case_results if r.case_id == "tier1-coverage-truncation")
    assert trunc_result.completion_status == ReviewCompletionStatus.INCOMPLETE
    assert trunc_result.tier1_coverage_ratio is not None
    assert 0.0 < trunc_result.tier1_coverage_ratio < 1.0
    assert trunc_result.tier1_truncated_bytes > 0
    assert "app/auth_policy.py" in trunc_result.truncated_files

    # Clean control had 0 false positives
    assert report.overall.clean_control_cases == 1
    assert report.overall.clean_control_false_positives == 0
    assert report.by_risk_class["clean_control"].precision is None
    assert report.by_risk_class["clean_control"].blocker_recall is None

    # Exact call count: 6 single-call unified discovery cases = 6
    assert report.overall.total_calls == 6
    # Provider duration: 25 + 30 + 20 + 15 + 40 + 35 = 165 ms
    assert report.overall.provider_duration_ms == 165
    assert report.overall.wall_duration_ms >= 0

    # Verify all required slice dimensions are populated
    assert set(report.by_risk_class) == {
        "clean_control",
        "concurrency",
        "contract",
        "correctness",
        "security",
    }
    assert set(report.by_diff_size_bucket) == {"small", "medium", "large"}
    assert set(report.by_runner) == {"mock"}
    assert set(report.by_model) == {"mock-v1"}
    assert set(report.by_policy_profile) == {"baseline"}


def test_false_refutation_rate_unresolved_escape_clean_fp_and_unmeasured_tier1() -> None:
    # 1. False refutation rate via explicit Skeptic blocking_only mode
    cases = load_eval_suite(BUILTIN_FIXTURES_DIR)
    local_case = next(c for c in cases if c.case_id == "pr53-local-deletion-race")

    primary_scenario = MockScenario(
        findings_by_round={
            0: [
                MockFindingSpec(
                    severity=FindingSeverity.BLOCKER,
                    category="concurrency",
                    file_path="hosts/local.py",
                    line=38,
                    title="Non-CAS update-ref -d deletion race",
                    detail="Missing source_sha allows concurrent push deletion.",
                    evidence_trace="hosts/local.py:38 omits source_sha.",
                ),
                MockFindingSpec(
                    severity=FindingSeverity.MAJOR,
                    category="correctness",
                    file_path="hosts/local.py",
                    line=28,
                    title="Speculative empty string check",
                    detail="Unrelated false positive finding.",
                    evidence_trace="hosts/local.py:28.",
                ),
            ]
        },
        review_duration_ms=22,
    )
    primary_delegate = MockRunner(scenarios={"EVAL-001": primary_scenario})

    def _refute_both(req: ReviewRequest) -> Any:
        if req.review_mode == ReviewMode.SKEPTIC_VERIFY:
            verdicts = [
                FindingVerificationVerdict(
                    finding_id=f.id,
                    confirmed=False,
                    rationale="Refuted in skeptic test.",
                )
                for f in req.prior_findings
            ]
            from forgecruise.models import ReviewResult

            return ReviewResult(
                summary="Refuted both candidates.",
                verdicts=verdicts,
                duration_ms=18,
            )
        return primary_delegate.run_review(req)

    skeptic_runner = MockRunner(scenarios={"EVAL-001": MockScenario(review_handler=_refute_both)})

    ref_report = run_review_eval_suite(
        [local_case],
        runner=skeptic_runner,
        policy=ReviewPolicyConfig(skeptic_verifier_mode="blocking_only"),
    )
    assert ref_report.overall.false_refutation_numerator == 1
    assert ref_report.overall.false_refutation_denominator == 2
    assert ref_report.overall.false_refutation_rate == pytest.approx(0.5)
    assert ref_report.overall.blocker_recall == pytest.approx(0.0)
    assert ref_report.overall.total_calls == 2
    assert ref_report.overall.provider_duration_ms == 40

    # 2. Unresolved ledger escape rate when Round-1 LEDGER_AUDIT falsely closes r0-f1
    round1_case = next(c for c in cases if c.case_id == "round1-unresolved-ledger-escape")
    esc_runner = MockRunner(scenarios=_builtin_detecting_scenarios(escape_round1_ledger=True))
    esc_report = run_review_eval_suite([round1_case], runner=esc_runner)
    assert esc_report.overall.unresolved_ledger_escape_numerator == 1
    assert esc_report.overall.unresolved_ledger_escape_denominator == 1
    assert esc_report.overall.unresolved_ledger_escape_rate == pytest.approx(1.0)
    assert esc_report.case_results[0].escaped_unresolved_ledger_ids == ["r0-f1"]

    # 3. Clean control false positive + forbidden false positive hit scoring
    clean_case = next(c for c in cases if c.case_id == "clean-control-diff")
    fp_runner = MockRunner(
        scenarios=_builtin_detecting_scenarios(clean_control_false_positive=True)
    )
    fp_report = run_review_eval_suite([clean_case], runner=fp_runner)
    assert fp_report.overall.clean_control_false_positives == 1
    assert fp_report.overall.forbidden_false_positive_hits == 1
    assert fp_report.overall.precision_numerator == 0
    assert fp_report.overall.precision_denominator == 1
    assert fp_report.overall.precision == pytest.approx(0.0)

    # 4. Unmeasured tier1_coverage_ratio stays None (NEVER fabricated as 1.0!)
    docs_only_case = ReviewEvalCase(
        case_id="docs-only-unmeasured-tier1",
        title="Docs-only change has zero Tier-1 bytes",
        risk_class="clean_control",
        spec_id="EVAL-050",
        base_files={"README.md": "# Title\n"},
        head_files={"README.md": "# Title\n\nAdded usage notes.\n"},
        expected_defects=[],
    )
    docs_report = run_review_eval_suite([docs_only_case], runner=MockRunner())
    assert docs_report.case_results[0].tier1_coverage_ratio is None
    assert docs_report.overall.tier1_coverage_ratio is None
    assert docs_report.overall.tier1_coverage_measured_cases == 0
    assert docs_report.overall.tier1_coverage_unmeasured_cases == 1


def test_compare_eval_reports_detects_regressions_and_roundtrips_json(tmp_path: Path) -> None:
    cases = load_eval_suite(BUILTIN_FIXTURES_DIR)

    baseline_report = run_review_eval_suite(
        cases,
        runner=MockRunner(scenarios=_builtin_detecting_scenarios()),
        model="model-a",
        policy_profile="default",
        suite_name="baseline-run",
    )
    report_path = save_eval_report(baseline_report, tmp_path / "baseline.json")
    reloaded_baseline = load_eval_report(report_path)
    assert reloaded_baseline == baseline_report

    # Identical report -> zero regressions
    no_diff = compare_eval_reports(reloaded_baseline, baseline_report)
    assert isinstance(no_diff, ReviewEvalBaselineDiff)
    assert not no_diff.has_regressions
    assert no_diff.regressions == []

    # Regressed run: ledger escape + clean control FP + higher provider duration & calls
    regressed_scenarios = _builtin_detecting_scenarios(
        escape_round1_ledger=True,
        clean_control_false_positive=True,
    )
    for sc in regressed_scenarios.values():
        sc.review_duration_ms = 250

    current_report = run_review_eval_suite(
        cases,
        runner=MockRunner(scenarios=regressed_scenarios),
        model="model-a",
        policy_profile="default",
        suite_name="candidate-run",
    )

    diff = compare_eval_reports(current_report, reloaded_baseline)
    assert diff.has_regressions
    overall_regressed_metrics = {
        item.metric for item in diff.regressions if item.slice_dimension == "overall"
    }
    assert {
        "blocker_recall",
        "precision",
        "unresolved_ledger_escape_rate",
        "clean_control_false_positives",
        "forbidden_false_positive_hits",
        "provider_duration_ms",
    } <= overall_regressed_metrics

    # Also verify direct slice-level coverage drop, false refutation regression, and slice deltas
    base_case_res = baseline_report.case_results[0].model_copy(
        update={
            "tier1_coverage_ratio": 1.0,
            "total_calls": 1,
            "false_refutation_count": 0,
            "refuted_findings_count": 0,
        }
    )
    curr_case_res = baseline_report.case_results[0].model_copy(
        update={
            "model": "model-b",
            "tier1_coverage_ratio": 0.5,
            "total_calls": 3,
            "false_refutation_count": 1,
            "refuted_findings_count": 1,
            "completion_status": ReviewCompletionStatus.INCOMPLETE,
        }
    )
    rep_a = build_eval_matrix_report([base_case_res], suite_name="a")
    rep_b = build_eval_matrix_report([curr_case_res], suite_name="b")
    ab_diff = compare_eval_reports(rep_b, rep_a)
    assert ab_diff.has_regressions
    ab_metrics = {item.metric for item in ab_diff.regressions if item.slice_dimension == "overall"}
    assert {
        "tier1_coverage_ratio",
        "false_refutation_rate",
        "incomplete_rate",
        "total_calls",
    } <= ab_metrics
    assert "model:model-b" in ab_diff.new_slices
    assert "model:model-a" in ab_diff.missing_slices


def test_multi_target_matrix_slices_across_runners_models_and_policies() -> None:
    cases = load_eval_suite(BUILTIN_FIXTURES_DIR)[:2]
    target_a = ReviewEvalTarget(
        runner=MockRunner(scenarios=_builtin_detecting_scenarios()),
        runner_name="codex",
        model="gpt-5-codex",
        policy_profile="standard",
        policy=ReviewPolicyConfig(require_evidence_trace=False),
    )
    target_b = ReviewEvalTarget(
        runner=MockRunner(scenarios=_builtin_detecting_scenarios()),
        runner_name="antigravity",
        model="gemini-pro",
        policy_profile="strict",
        policy=ReviewPolicyConfig(require_evidence_trace=True),
    )

    matrix = run_review_eval_suite(cases, targets=[target_a, target_b], suite_name="ab-matrix")
    assert isinstance(matrix, ReviewEvalMatrixReport)
    assert matrix.overall.total_cases == 4
    assert set(matrix.by_runner) == {"codex", "antigravity"}
    assert set(matrix.by_model) == {"gpt-5-codex", "gemini-pro"}
    assert set(matrix.by_policy_profile) == {"standard", "strict"}
    assert matrix.by_runner["codex"].blocker_recall == pytest.approx(1.0)
    assert matrix.by_runner["antigravity"].blocker_recall == pytest.approx(1.0)

    # Empty slice aggregation returns None for all ratio metrics (never fabricated 1.0)
    empty_slice = aggregate_slice_metrics([], slice_dimension="overall", slice_value="all")
    assert isinstance(empty_slice, ReviewEvalSliceMetrics)
    assert empty_slice.tier1_coverage_ratio is None
    assert empty_slice.blocker_recall is None
    assert empty_slice.precision is None
    assert empty_slice.incomplete_rate is None
    assert empty_slice.failed_rate is None
    assert empty_slice.skipped_rate is None


def test_builtin_fixtures_load_without_deprecation_warnings_and_use_pinned_ref_protocol() -> None:
    import warnings

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        cases = load_eval_suite(BUILTIN_FIXTURES_DIR)
    deprecation_warnings = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert deprecation_warnings == []

    # Verify large-diff late defect case (EVAL-005) runs cleanly under pinned-ref inspection
    # (include_working_tree=False, populated diff_manifest) and catches late defect at line 591+.
    large_case = next(c for c in cases if c.case_id == "tier1-coverage-truncation")
    observed_requests: list[ReviewRequest] = []

    def _pinned_ref_handler(req: ReviewRequest) -> ReviewResult:
        observed_requests.append(req)
        return MockRunner(
            scenarios={
                "EVAL-005": MockScenario(
                    findings_by_round={
                        0: [
                            MockFindingSpec(
                                severity=FindingSeverity.BLOCKER,
                                category="security",
                                file_path="app/auth_policy.py",
                                line=594,
                                title="verify_bearer_token allows dev-bypass- prefix",
                                detail="Hardcoded dev-bypass- prefix grants unauthenticated auth.",
                                evidence_trace=(
                                    "app/auth_policy.py:594 returns True on dev-bypass-."
                                ),
                            )
                        ]
                    }
                )
            }
        ).run_review(req)

    report = run_review_eval_suite(
        [large_case],
        runner=MockRunner(scenarios={"EVAL-005": MockScenario(review_handler=_pinned_ref_handler)}),
    )
    assert len(observed_requests) == 1
    assert observed_requests[0].include_working_tree is False
    assert [entry.path for entry in observed_requests[0].diff_manifest] == ["app/auth_policy.py"]
    assert report.overall.blocker_recall == pytest.approx(1.0)
    assert report.overall.complete_with_findings_cases == 1
    assert report.overall.complete_zero_finding_passes == 0
    assert report.overall.incomplete_cases == 0
    assert report.overall.failed_cases == 0
    assert report.overall.skipped_cases == 0
    assert report.case_results[0].execution_outcome == "complete_with_findings"


def test_outcome_separation_distinguishes_zero_finding_pass_from_failed_skipped_incomplete(
    tmp_path: Path,
) -> None:
    clean_pass_case = ReviewEvalCase(
        case_id="clean-pass",
        title="Clean control complete pass",
        risk_class="clean_control",
        spec_id="EVAL-101",
        base_files={"app/ok.py": "x = 1\n"},
        head_files={"app/ok.py": "x = 2\n"},
    )
    malformed_case = ReviewEvalCase(
        case_id="malformed-incomplete",
        title="Malformed output incomplete control",
        risk_class="clean_control",
        spec_id="EVAL-102",
        base_files={"app/a.py": "a = 1\n"},
        head_files={"app/a.py": "a = 2\n"},
    )
    crashed_case = ReviewEvalCase(
        case_id="runner-crash-failed",
        title="Runner exception failed control",
        risk_class="clean_control",
        spec_id="EVAL-103",
        base_files={"app/b.py": "b = 1\n"},
        head_files={"app/b.py": "b = 2\n"},
    )
    skipped_case = ReviewEvalCase(
        case_id="declared-skipped",
        title="Declarative skipped control",
        risk_class="clean_control",
        spec_id="EVAL-104",
        base_files={"app/c.py": "c = 1\n"},
        head_files={"app/c.py": "c = 2\n"},
        skip_reason="Skipped in smoke matrix",
    )

    def _crash_handler(_req: ReviewRequest) -> ReviewResult:
        synthetic_token = "ghp_" + "1234567890" * 4
        raise RuntimeError(f"subprocess failed with token {synthetic_token}")

    runner = MockRunner(
        scenarios={
            "EVAL-101": MockScenario(findings_by_round={0: []}),
            "EVAL-102": MockScenario(
                review_handler=lambda _req: ReviewResult(
                    summary="Malformed JSON response",
                    findings=[],
                    completion_status=ReviewCompletionStatus.INCOMPLETE,
                    incomplete_reason="malformed reviewer JSON output",
                    duration_ms=12,
                )
            ),
            "EVAL-103": MockScenario(review_handler=_crash_handler),
        }
    )

    report = run_review_eval_suite(
        [clean_pass_case, malformed_case, crashed_case, skipped_case],
        runner=runner,
        suite_name="outcome-separation",
    )
    by_id = {item.case_id: item for item in report.case_results}

    # Genuine COMPLETE zero-finding pass
    assert by_id["clean-pass"].completion_status == ReviewCompletionStatus.COMPLETE
    assert by_id["clean-pass"].execution_outcome == "complete_zero_finding_pass"
    assert by_id["clean-pass"].passed is True

    # Malformed output -> INCOMPLETE (NOT a zero-finding pass)
    assert by_id["malformed-incomplete"].completion_status == ReviewCompletionStatus.INCOMPLETE
    assert by_id["malformed-incomplete"].execution_outcome == "incomplete"
    assert by_id["malformed-incomplete"].passed is False

    # Runner exception -> FAILED with secret redaction (NOT a zero-finding pass)
    assert by_id["runner-crash-failed"].completion_status == ReviewCompletionStatus.FAILED
    assert by_id["runner-crash-failed"].execution_outcome == "failed"
    assert by_id["runner-crash-failed"].passed is False
    assert "ghp_" not in (by_id["runner-crash-failed"].incomplete_reason or "")

    # Skipped case -> SKIPPED with 0 calls (NOT a zero-finding pass)
    assert by_id["declared-skipped"].completion_status is None
    assert by_id["declared-skipped"].execution_outcome == "skipped"
    assert by_id["declared-skipped"].passed is False
    assert by_id["declared-skipped"].total_calls == 0

    o = report.overall
    assert o.total_cases == 4
    assert o.complete_cases == 1
    assert o.complete_zero_finding_passes == 1
    assert o.complete_with_findings_cases == 0
    assert o.incomplete_cases == 1
    assert o.failed_cases == 1
    assert o.skipped_cases == 1
    assert o.incomplete_rate == pytest.approx(0.25)
    assert o.failed_rate == pytest.approx(0.25)
    assert o.skipped_rate == pytest.approx(0.25)
    assert o.clean_control_cases == 4
    assert o.clean_control_complete_passes == 1
    assert o.clean_control_false_positives == 0

    # Baseline comparison flags failed_rate and skipped_rate regressions and treats
    # pre-REFACTOR-009 tier1_coverage_ratio -> None as uncomparable (not a false regression).
    clean_baseline_report = run_review_eval_suite(
        [
            clean_pass_case,
            malformed_case,
            crashed_case,
            skipped_case.model_copy(update={"skip_reason": None}),
        ],
        runner=MockRunner(),
        suite_name="clean-baseline",
    )
    baseline_with_legacy_cov = build_eval_matrix_report(
        [
            item.model_copy(update={"tier1_coverage_ratio": 1.0})
            for item in clean_baseline_report.case_results
        ],
        suite_name="legacy-cov-baseline",
    )
    diff = compare_eval_reports(report, baseline_with_legacy_cov)
    assert diff.has_regressions
    regressed_overall = {d.metric for d in diff.regressions if d.slice_dimension == "overall"}
    assert {"incomplete_rate", "failed_rate", "skipped_rate"} <= regressed_overall
    assert "tier1_coverage_ratio" not in regressed_overall
    tier1_delta = next(d for d in diff.overall_deltas if d.metric == "tier1_coverage_ratio")
    assert tier1_delta.status == "uncomparable"

    # load_eval_report transparently unwraps CLI `--json` envelopes
    envelope_path = tmp_path / "cli_envelope.json"
    envelope_path.write_text(
        json.dumps(
            {
                "ok": True,
                "report": report.model_dump(mode="json"),
                "baseline_diff": None,
                "output_path": None,
            }
        ),
        encoding="utf-8",
    )
    assert load_eval_report(envelope_path) == report


def test_overlay_rejects_symlink_components(tmp_path: Path) -> None:
    from forgecruise.harness.review_eval import _apply_file_overlay

    metadata = tmp_path / ".git"
    metadata.mkdir()
    (metadata / "config").write_text("original")
    (tmp_path / "link").symlink_to(metadata)
    (tmp_path / "leaf").symlink_to(metadata / "config")
    for path in ("link/config", "leaf"):
        with pytest.raises(ReviewEvalError, match="Unsafe"):
            _apply_file_overlay(tmp_path, {path: "replacement"})
    assert (metadata / "config").read_text() == "original"


def test_les_009_scoped_discovery_ledger_blinding_contract(
    followup_case: ReviewEvalCase,
    tmp_path: Path,
) -> None:
    """LES-009: scoped DISCOVERY ledger blinding via frozen-ledger helpers."""
    from forgecruise.harness.review_eval import _reviews_frozen_ledger, _verify_blinded_ledger

    blinded_spec = build_blinded_spec(followup_case)

    def _make_req(
        *,
        mode: ReviewMode,
        scoped_followup: bool,
        prior: list[ReviewFinding] | None = None,
    ) -> ReviewRequest:
        return ReviewRequest(
            run_id="eval-les-009",
            spec=blinded_spec,
            worktree_path=tmp_path,
            base_sha="a" * 40,
            prev_head_sha="b" * 40,
            head_sha="c" * 40,
            round_num=1,
            review_mode=mode,
            scoped_followup=scoped_followup,
            prior_findings=prior if prior is not None else list(followup_case.prior_findings),
        )

    # 1. `_reviews_frozen_ledger` classifies scoped DISCOVERY and LEDGER_AUDIT accurately.
    assert _reviews_frozen_ledger(_make_req(mode=ReviewMode.DISCOVERY, scoped_followup=True))
    assert _reviews_frozen_ledger(_make_req(mode=ReviewMode.LEDGER_AUDIT, scoped_followup=False))
    assert not _reviews_frozen_ledger(_make_req(mode=ReviewMode.DISCOVERY, scoped_followup=False))
    assert not _reviews_frozen_ledger(
        _make_req(mode=ReviewMode.FINAL_BLOCKER_AUDIT, scoped_followup=False)
    )

    # 2. Clean scoped DISCOVERY passes `_verify_blinded_ledger`.
    clean_req = _make_req(mode=ReviewMode.DISCOVERY, scoped_followup=True)
    _verify_blinded_ledger(followup_case, clean_req)

    # 3. Every inspected ledger field rejects case_id, oracle.id, and oracle.invariant leaks
    #    (case-insensitively) under scoped DISCOVERY.
    oracle = followup_case.expected_defects[0]
    inspected_fields = [
        ("id", followup_case.case_id.upper()),
        ("category", oracle.id.lower()),
        ("file_path", f"src/{oracle.id}.py"),
        ("title", f"Leak: {followup_case.case_id}"),
        ("detail", f"Details referencing {oracle.invariant.upper()}"),
        ("evidence_trace", f"Trace mentioning {oracle.id}"),
        ("disposition_reason", oracle.invariant),
    ]
    for field_name, leaky_val in inspected_fields:
        mutated_prior = followup_case.prior_findings[0].model_copy(update={field_name: leaky_val})
        scoped_req = _make_req(
            mode=ReviewMode.DISCOVERY,
            scoped_followup=True,
            prior=[mutated_prior],
        )
        with pytest.raises(ReviewEvalBlindingError):
            _verify_blinded_ledger(followup_case, scoped_req)

        # Unscoped DISCOVERY does not review the frozen ledger, so verification is a no-op.
        unscoped_req = _make_req(
            mode=ReviewMode.DISCOVERY,
            scoped_followup=False,
            prior=[mutated_prior],
        )
        _verify_blinded_ledger(followup_case, unscoped_req)

    # 4. End-to-end suite execution rejects a leaked prior finding field before invoking runner.
    leaky_case = followup_case.model_copy(
        deep=True,
        update={
            "prior_findings": [
                followup_case.prior_findings[0].model_copy(
                    update={"detail": f"Contains leaked oracle {oracle.invariant}"}
                )
            ]
        },
    )
    runner = MockRunner()
    with pytest.raises(ReviewEvalBlindingError):
        run_review_eval_suite([leaky_case], runner=runner)
    assert runner.review_calls == []
