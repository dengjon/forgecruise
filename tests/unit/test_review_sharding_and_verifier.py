"""Unit tests for Round-0 diff sharding, deduplication, and independent Skeptic Verifier."""

from __future__ import annotations

import contextlib
import inspect
import threading
import time
from pathlib import Path
from unittest.mock import Mock, call

import pytest
from forgecruise.config import ReviewPolicyConfig, load_config
from forgecruise.models import (
    CodingRequest,
    CodingResult,
    FindingDisposition,
    FindingSeverity,
    FindingVerificationVerdict,
    Lesson,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.review import (
    ReadOnlyReviewViolationError,
    ReviewOrchestrator,
    apply_skeptic_verdicts,
    merge_and_dedupe_shard_findings,
    partition_diff_shards,
    split_unified_diff_by_file,
)
from forgecruise.runners._protocol import (
    RunnerExecutionError,
    RunnerTimeoutError,
    TransientRunnerError,
)
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario
from forgecruise.workspace import GitWorktreeSandbox, combine_stop_events


def _sample_spec() -> SpecContract:
    return SpecContract(
        id="FEAT-014",
        slug="sharding-and-skeptic",
        title="Add sharded Round-0 review and independent Skeptic Verifier",
        kind=SpecKind.FEAT,
        status=SpecStatus.ACTIVE,
        target_branch="main",
        allowed_paths=["app/"],
        body_markdown="## Goal\nDeliver sharded Round-0 review and Skeptic Verifier.\n",
    )


def _make_finding(
    *,
    fid: str = "run-001-r0-f1",
    round_num: int = 0,
    severity: FindingSeverity = FindingSeverity.MAJOR,
    category: str = "correctness",
    file_path: str | None = "app/service.py",
    line: int | None = 10,
    title: str = "Missing null check on payload",
    detail: str = "Raises AttributeError when payload is None.",
    evidence_trace: str = "",
    spec_clause: str | None = None,
) -> ReviewFinding:
    return ReviewFinding(
        id=fid,
        run_id="run-001",
        round_num=round_num,
        severity=severity,
        category=category,
        file_path=file_path,
        line=line,
        title=title,
        detail=detail,
        evidence_trace=evidence_trace,
        spec_clause=spec_clause,
    )


def _make_file_diff(path: str, payload_bytes: int) -> str:
    line = "+" + ("x" * 78) + "\n"
    count = max(1, payload_bytes // len(line))
    return (
        f"diff --git a/{path} b/{path}\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        f"+++ b/{path}\n"
        f"@@ -0,0 +1,{count} @@\n" + (line * count)
    )


def test_split_unified_diff_by_file_preserves_standard_rename_delete_and_binary() -> None:
    diff_text = (
        "diff --git a/forgecruise/models.py b/forgecruise/models.py\n"
        "index 111..222 100644\n"
        "--- a/forgecruise/models.py\n"
        "+++ b/forgecruise/models.py\n"
        "@@ -1,2 +1,3 @@\n"
        " x = 1\n"
        "+y = 2\n"
        "diff --git a/old/legacy.py b/new/renamed.py\n"
        "similarity index 100%\n"
        "rename from old/legacy.py\n"
        "rename to new/renamed.py\n"
        "diff --git a/obsolete.py b/obsolete.py\n"
        "deleted file mode 100644\n"
        "index 333..000\n"
        "--- a/obsolete.py\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-DEAD = True\n"
        "diff --git a/assets/logo.png b/assets/logo.png\n"
        "new file mode 100644\n"
        "index 0000000..abcdef1\n"
        "Binary files /dev/null and b/assets/logo.png differ\n"
        'diff --git "a/dir with space/my file.py" "b/dir with space/my file.py"\n'
        "index 444..555 100644\n"
        '--- "a/dir with space/my file.py"\n'
        '+++ "b/dir with space/my file.py"\n'
        "@@ -1 +1 @@\n"
        "-a = 1\n"
        "+a = 2\n"
    )

    parts = split_unified_diff_by_file(diff_text)
    assert [path for path, _ in parts] == [
        "forgecruise/models.py",
        "new/renamed.py",
        "obsolete.py",
        "assets/logo.png",
        "dir with space/my file.py",
    ]
    assert "rename to new/renamed.py" in parts[1][1]
    assert "Binary files /dev/null and b/assets/logo.png differ" in parts[3][1]
    assert "".join(chunk for _, chunk in parts) == diff_text
    assert split_unified_diff_by_file("") == []
    assert split_unified_diff_by_file("   \n\t\n") == []


def test_partition_diff_shards_clusters_by_module_handles_oversized_and_caps_shards() -> None:
    file_diffs = [
        ("forgecruise/hosts/github.py", _make_file_diff("forgecruise/hosts/github.py", 1200)),
        ("forgecruise/api/app.py", _make_file_diff("forgecruise/api/app.py", 1200)),
        ("forgecruise/hosts/local.py", _make_file_diff("forgecruise/hosts/local.py", 1200)),
        ("forgecruise/api/routes.py", _make_file_diff("forgecruise/api/routes.py", 1200)),
        ("tests/unit/test_a.py", _make_file_diff("tests/unit/test_a.py", 1200)),
        ("tests/unit/test_b.py", _make_file_diff("tests/unit/test_b.py", 1200)),
    ]

    shards_a = partition_diff_shards(file_diffs, max_shard_bytes=3200, max_shards=6)
    shards_b = partition_diff_shards(list(reversed(file_diffs)), max_shard_bytes=3200, max_shards=6)

    # Fully deterministic regardless of input order
    assert shards_a == shards_b
    assert len(shards_a) == 3
    assert [s.index for s in shards_a] == [1, 2, 3]
    assert all(s.total == 3 for s in shards_a)

    # Module affinity keeps sibling files together in the same shard
    shard_file_sets = [set(s.files) for s in shards_a]
    assert {"forgecruise/api/app.py", "forgecruise/api/routes.py"} in shard_file_sets
    assert {"forgecruise/hosts/github.py", "forgecruise/hosts/local.py"} in shard_file_sets
    assert {"tests/unit/test_a.py", "tests/unit/test_b.py"} in shard_file_sets

    # Single oversized file (> max_shard_bytes) is preserved gracefully without dropping
    with_oversized = [
        ("forgecruise/huge.py", _make_file_diff("forgecruise/huge.py", 9000)),
        ("forgecruise/small_a.py", _make_file_diff("forgecruise/small_a.py", 800)),
        ("forgecruise/small_b.py", _make_file_diff("forgecruise/small_b.py", 800)),
    ]
    oversized_shards = partition_diff_shards(with_oversized, max_shard_bytes=3000, max_shards=4)
    flattened = sorted(path for shard in oversized_shards for path in shard.files)
    assert flattened == [
        "forgecruise/huge.py",
        "forgecruise/small_a.py",
        "forgecruise/small_b.py",
    ]
    assert any(shard.files == ["forgecruise/huge.py"] for shard in oversized_shards)

    # Hard cap on max_shards merges excess buckets without dropping any file
    capped = partition_diff_shards(file_diffs, max_shard_bytes=1600, max_shards=2)
    assert len(capped) == 2
    assert sorted(path for shard in capped for path in shard.files) == sorted(
        path for path, _ in file_diffs
    )
    assert partition_diff_shards([], max_shard_bytes=4096, max_shards=4) == []


def test_merge_and_dedupe_shard_findings_keeps_highest_severity_and_richest_trace() -> None:
    shard1 = ReviewResult(
        summary="Shard 1 findings",
        findings=[
            _make_finding(
                fid="tmp-s1-f1",
                severity=FindingSeverity.MAJOR,
                category="correctness",
                file_path="app/service.py",
                line=10,
                title="Missing null check on payload",
                detail="Short note.",
                evidence_trace="app/service.py:10 -> None",
            ),
            _make_finding(
                fid="tmp-s1-f2",
                severity=FindingSeverity.MAJOR,
                category="correctness",
                file_path="app/service.py",
                line=12,
                title="Unclosed file handle in load_data",
                detail="Leak on exception path.",
                evidence_trace="app/service.py:12 -> open() without with",
            ),
        ],
        output_log="shard 1 log",
        duration_ms=110,
    )
    shard2 = ReviewResult(
        summary="Shard 2 findings",
        findings=[
            # Duplicate of shard1 f1 on nearby line with higher severity & richer evidence
            _make_finding(
                fid="tmp-s2-f1",
                severity=FindingSeverity.BLOCKER,
                category="correctness",
                file_path="./app/service.py",
                line=11,
                title="Payload null check missing in handler",
                detail="When request body is None, handler dereferences payload.id and crashes.",
                evidence_trace=(
                    "app/service.py:11 -> handle(None) -> payload.id -> AttributeError crash"
                ),
                spec_clause="Goal: Guard empty payloads",
            ),
            # Distinct finding in late file
            _make_finding(
                fid="tmp-s2-f2",
                severity=FindingSeverity.MINOR,
                category="security",
                file_path="app/zeta.py",
                line=45,
                title="Hardcoded fallback timeout",
                detail="Consider making timeout configurable.",
            ),
        ],
        output_log="shard 2 log",
        duration_ms=140,
    )

    merged = merge_and_dedupe_shard_findings([shard1, shard2], run_id="run-007", round_num=0)
    assert merged.passed is False
    assert merged.duration_ms == 250
    assert "[Shard 1/2]" in merged.output_log
    assert "[Shard 2/2]" in merged.output_log
    assert [f.id for f in merged.findings] == [
        "run-007-r0-f1",
        "run-007-r0-f2",
        "run-007-r0-f3",
    ]

    # Deduplicated finding retains BLOCKER severity and richest evidence_trace + spec_clause
    top = merged.findings[0]
    assert top.severity == FindingSeverity.BLOCKER
    assert "AttributeError crash" in top.evidence_trace
    assert top.spec_clause == "Goal: Guard empty payloads"

    # Distinct nearby finding in same file was NOT falsely collapsed
    assert merged.findings[1].title == "Unclosed file handle in load_data"
    assert merged.findings[2].file_path == "app/zeta.py"


def test_apply_skeptic_verdicts_refutes_downgrades_prevents_escalation_and_fails_safe() -> None:
    findings = [
        _make_finding(fid="f1", severity=FindingSeverity.BLOCKER, title="False positive crash"),
        _make_finding(fid="f2", severity=FindingSeverity.BLOCKER, title="Overstated blocker"),
        _make_finding(fid="f3", severity=FindingSeverity.MINOR, title="Escalation target"),
        _make_finding(fid="f4", severity=FindingSeverity.MAJOR, title="Missing verdict fail-safe"),
        _make_finding(fid="f5", severity=FindingSeverity.NIT, title="Refuted nit"),
    ]
    verdicts = [
        FindingVerificationVerdict(
            finding_id="f1",
            confirmed=False,
            rationale="Upstream validator on line 4 already rejects None.",
        ),
        FindingVerificationVerdict(
            finding_id="f2",
            confirmed=True,
            adjusted_severity=FindingSeverity.MINOR,
            rationale="Real edge case, but only affects log formatting (non-blocking).",
        ),
        FindingVerificationVerdict(
            finding_id="f3",
            confirmed=True,
            adjusted_severity=FindingSeverity.BLOCKER,
            rationale="Attempted upward escalation must be ignored.",
        ),
        FindingVerificationVerdict(
            finding_id="f5",
            confirmed=False,
            rationale="Matches existing module style.",
        ),
        FindingVerificationVerdict(
            finding_id="f-unknown",
            confirmed=True,
            rationale="Fabricated ID must be ignored.",
        ),
    ]

    updated = apply_skeptic_verdicts(findings, verdicts)
    assert len(updated) == 5
    by_id = {item.id: item for item in updated}

    # f1: refuted blocker -> minor + original_severity + REFUTED_BY_VERIFIER
    assert by_id["f1"].severity == FindingSeverity.MINOR
    assert by_id["f1"].original_severity == FindingSeverity.BLOCKER
    assert by_id["f1"].disposition == FindingDisposition.REFUTED_BY_VERIFIER
    assert "Upstream validator" in by_id["f1"].disposition_reason

    # f2: confirmed with lower adjusted_severity -> downgraded with original_severity preserved
    assert by_id["f2"].severity == FindingSeverity.MINOR
    assert by_id["f2"].original_severity == FindingSeverity.BLOCKER
    assert by_id["f2"].disposition == FindingDisposition.ACTIVE
    assert "log formatting" in by_id["f2"].disposition_reason

    # f3: upward escalation blocked
    assert by_id["f3"].severity == FindingSeverity.MINOR
    assert by_id["f3"].original_severity is None

    # f4: missing verdict preserved unchanged (fail-safe)
    assert by_id["f4"].severity == FindingSeverity.MAJOR
    assert by_id["f4"].disposition == FindingDisposition.ACTIVE

    # f5: refuted nit keeps NIT severity (no escalation to MINOR)
    assert by_id["f5"].severity == FindingSeverity.NIT
    assert by_id["f5"].disposition == FindingDisposition.REFUTED_BY_VERIFIER


def test_orchestrator_sharded_parallel_round0_and_readonly_guard(temp_repo: Path) -> None:
    assert "lessons" not in inspect.signature(ReviewOrchestrator.execute_review).parameters

    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    spec = _sample_spec()
    wt_path, base_sha = sandbox.prepare_worktree(spec.id, "fc/FEAT-014-shard", "main")
    try:
        big_body_a = "\n".join(f"A_{i} = {i}" for i in range(600)) + "\n"
        big_body_b = "\n".join(f"B_{i} = {i}" for i in range(600)) + "\n"
        (wt_path / "app" / "alpha" / "early.py").parent.mkdir(parents=True, exist_ok=True)
        (wt_path / "app" / "alpha" / "early.py").write_text(big_body_a, encoding="utf-8")
        (wt_path / "app" / "omega" / "late.py").parent.mkdir(parents=True, exist_ok=True)
        (wt_path / "app" / "omega" / "late.py").write_text(big_body_b, encoding="utf-8")
        head_sha = sandbox.commit_all(wt_path, "feat: large multi-module change")
        diff_text = sandbox.get_diff(wt_path, base_sha)
        assert len(diff_text.encode("utf-8")) > 10_000

        active_threads: set[int] = set()
        barrier = threading.Barrier(2)

        class ParallelMockRunner(MockRunner):
            def run_review(self, request: ReviewRequest) -> ReviewResult:
                if request.review_mode == ReviewMode.SHARD:
                    active_threads.add(threading.get_ident())
                    with contextlib.suppress(threading.BrokenBarrierError):
                        barrier.wait(timeout=2.0)
                return super().run_review(request)

        runner = ParallelMockRunner(
            {
                spec.id: MockScenario(
                    findings_by_round={
                        0: [
                            MockFindingSpec(
                                severity=FindingSeverity.MAJOR,
                                file_path="app/alpha/early.py",
                                line=5,
                                title="Early module defect",
                                detail="Bug in early file.",
                            ),
                            MockFindingSpec(
                                severity=FindingSeverity.BLOCKER,
                                file_path="app/omega/late.py",
                                line=10,
                                title="Late module defect",
                                detail="Bug in late file beyond 48KB offset.",
                            ),
                        ]
                    }
                )
            }
        )

        orch = ReviewOrchestrator(
            sandbox=sandbox,
            runner=runner,
            policy=ReviewPolicyConfig(
                shard_large_diffs=True,
                shard_diff_threshold_bytes=8192,
                max_review_shards=4,
                max_parallel_shards=2,
            ),
        )
        res = orch.execute_review(
            run_id="run-010",
            spec=spec,
            worktree_path=wt_path,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/alpha/early.py", "app/omega/late.py"],
        )

        assert res.passed is False
        # Both shards ran in parallel on separate worker threads
        assert len(active_threads) == 2
        shard_calls = [c for c in runner.review_calls if c.review_mode == ReviewMode.SHARD]
        assert len(shard_calls) == 2
        assert {c.shard_index for c in shard_calls} == {1, 2}
        assert all(c.shard_total == 2 for c in shard_calls)
        # Bugs in BOTH early and late files surfaced together in Round 0
        assert {f.file_path for f in res.findings} == {
            "app/alpha/early.py",
            "app/omega/late.py",
        }
        assert [f.id for f in res.findings] == ["run-010-r0-f1", "run-010-r0-f2"]

        # Read-only snapshot guard trips if any shard mutates the worktree
        class MutatingShardRunner(MockRunner):
            def run_review(self, request: ReviewRequest) -> ReviewResult:
                if request.shard_index == 2:
                    (request.worktree_path / "app" / "rogue_shard.py").write_text(
                        "TAMPER = 1\n", encoding="utf-8"
                    )
                return ReviewResult(summary="Clean", findings=[])

        rogue_orch = ReviewOrchestrator(
            sandbox=sandbox,
            runner=MutatingShardRunner(),
            policy=ReviewPolicyConfig(
                shard_large_diffs=True,
                shard_diff_threshold_bytes=8192,
                max_review_shards=4,
                max_parallel_shards=2,
            ),
        )
        with pytest.raises(ReadOnlyReviewViolationError, match="mutated read-only worktree"):
            rogue_orch.execute_review(
                run_id="run-011",
                spec=spec,
                worktree_path=wt_path,
                base_sha=base_sha,
                head_sha=head_sha,
                round_num=0,
                diff_text=diff_text,
                changed_files=["app/alpha/early.py", "app/omega/late.py"],
            )
    finally:
        sandbox.cleanup_worktree(wt_path)


def test_orchestrator_skeptic_verifier_auto_mode_failsafe_and_readonly_guard(
    temp_repo: Path,
) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    spec = _sample_spec()
    wt_path, base_sha = sandbox.prepare_worktree(spec.id, "fc/FEAT-014-skeptic", "main")
    try:
        (wt_path / "app" / "calc.py").write_text("VAL = 1\n", encoding="utf-8")
        head_sha = sandbox.commit_all(wt_path, "feat: add calc")
        diff_text = sandbox.get_diff(wt_path, base_sha)

        # 1. Default mode="auto" skips extra calls on MockRunner (100% backward compatible)
        mock_runner = MockRunner(
            {
                spec.id: MockScenario(
                    findings_by_round={
                        0: [
                            MockFindingSpec(
                                severity=FindingSeverity.MAJOR,
                                file_path="app/calc.py",
                                line=1,
                                title="Blocking mock finding",
                            )
                        ]
                    }
                )
            }
        )
        mock_orch = ReviewOrchestrator(sandbox=sandbox, runner=mock_runner)
        mock_res = mock_orch.execute_review(
            run_id="run-020",
            spec=spec,
            worktree_path=wt_path,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/calc.py"],
        )
        assert mock_res.passed is False
        assert len(mock_runner.review_calls) == 1
        assert mock_runner.review_calls[0].review_mode == ReviewMode.FULL

        # 2. Non-mock LLM runner with mode="auto":
        #    - Same-model / unknown-default skips zero-signal self-audit cleanly
        #    - Heterogeneous verifier model runs Skeptic Verifier automatically
        class FakeLLMRunner:
            def __init__(
                self,
                *,
                refute: bool = True,
                fail_verifier: bool = False,
                model: str | None = None,
                runner_kind: str = "fakellm",
            ) -> None:
                self.calls: list[ReviewRequest] = []
                self.refute = refute
                self.fail_verifier = fail_verifier
                self.model = model
                self.runner_kind = runner_kind

            def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
                return CodingResult(summary="noop")

            def run_review(self, request: ReviewRequest) -> ReviewResult:
                self.calls.append(request)
                if request.review_mode == ReviewMode.SKEPTIC_VERIFY:
                    if self.fail_verifier:
                        raise RunnerExecutionError("transient verifier timeout")
                    return ReviewResult(
                        summary="Verified candidate findings",
                        verdicts=[
                            FindingVerificationVerdict(
                                finding_id=item.id,
                                confirmed=not self.refute,
                                rationale="Verified against app/calc.py:1.",
                            )
                            for item in request.prior_findings
                        ],
                        duration_ms=25,
                    )
                return ReviewResult(
                    summary="Found 1 blocking issue",
                    findings=[
                        _make_finding(
                            fid=f"{request.run_id}-r{request.round_num}-f1",
                            severity=FindingSeverity.MAJOR,
                            file_path="app/calc.py",
                            line=1,
                            title="Speculative false positive",
                        )
                    ],
                    duration_ms=40,
                )

        # 2a. Same runner + unknown default model skips Skeptic under mode="auto"
        same_default_llm = FakeLLMRunner(refute=True, model=None)
        same_default_orch = ReviewOrchestrator(
            sandbox=sandbox,
            runner=same_default_llm,
            policy=ReviewPolicyConfig(skeptic_verifier_mode="auto"),
        )
        res_skipped = same_default_orch.execute_review(
            run_id="run-020b",
            spec=spec,
            worktree_path=wt_path,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/calc.py"],
        )
        assert res_skipped.passed is False
        assert [c.review_mode for c in same_default_llm.calls] == [ReviewMode.FULL]
        assert "identity_certainty=unknown" in res_skipped.output_log
        assert res_skipped.skeptic_summary is not None
        assert res_skipped.skeptic_summary.invoked is False
        assert res_skipped.skeptic_summary.skip_reason == "unknown_default"

        # 2b. Heterogeneous model runs Skeptic Verifier automatically under mode="auto"
        llm_refute = FakeLLMRunner(refute=True, model="reviewer-model-a")
        llm_orch = ReviewOrchestrator(
            sandbox=sandbox,
            runner=llm_refute,
            policy=ReviewPolicyConfig(
                skeptic_verifier_mode="auto",
                skeptic_verifier_model="verifier-model-b",
            ),
        )
        res_refuted = llm_orch.execute_review(
            run_id="run-021",
            spec=spec,
            worktree_path=wt_path,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/calc.py"],
        )
        assert res_refuted.passed is True
        assert [c.review_mode for c in llm_refute.calls] == [
            ReviewMode.FULL,
            ReviewMode.SKEPTIC_VERIFY,
        ]
        assert res_refuted.duration_ms == 65
        assert res_refuted.findings[0].severity == FindingSeverity.MINOR
        assert res_refuted.findings[0].original_severity == FindingSeverity.MAJOR
        assert res_refuted.findings[0].disposition == FindingDisposition.REFUTED_BY_VERIFIER
        assert len(res_refuted.verdicts) == 1

        # 3. Transient verifier error fails safe by preserving original blocking finding
        llm_flaky = FakeLLMRunner(fail_verifier=True, model="reviewer-model-a")
        flaky_orch = ReviewOrchestrator(
            sandbox=sandbox,
            runner=llm_flaky,
            policy=ReviewPolicyConfig(
                skeptic_verifier_mode="auto",
                skeptic_verifier_model="verifier-model-b",
            ),
        )
        res_failsafe = flaky_orch.execute_review(
            run_id="run-022",
            spec=spec,
            worktree_path=wt_path,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/calc.py"],
        )
        assert res_failsafe.passed is False
        assert res_failsafe.findings[0].severity == FindingSeverity.MAJOR
        assert res_failsafe.findings[0].disposition == FindingDisposition.ACTIVE
        assert "Fail-safe fallback" in res_failsafe.output_log

        # 4. Separate heterogeneous skeptic_verifier_runner (distinct runner kind) and mode="off"
        primary_llm = FakeLLMRunner(refute=False, runner_kind="codex")
        dedicated_verifier = FakeLLMRunner(refute=True, runner_kind="antigravity")
        split_orch = ReviewOrchestrator(
            sandbox=sandbox,
            runner=primary_llm,
            skeptic_verifier_runner=dedicated_verifier,
            policy=ReviewPolicyConfig(skeptic_verifier_mode="auto"),
        )
        res_split = split_orch.execute_review(
            run_id="run-023",
            spec=spec,
            worktree_path=wt_path,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/calc.py"],
        )
        assert res_split.passed is True
        assert len(primary_llm.calls) == 1
        assert len(dedicated_verifier.calls) == 1
        assert dedicated_verifier.calls[0].review_mode == ReviewMode.SKEPTIC_VERIFY

        off_llm = FakeLLMRunner(refute=True, model="reviewer-model-a")
        off_orch = ReviewOrchestrator(
            sandbox=sandbox,
            runner=off_llm,
            policy=ReviewPolicyConfig(
                skeptic_verifier_mode="off",
                skeptic_verifier_model="verifier-model-b",
            ),
        )
        res_off = off_orch.execute_review(
            run_id="run-024",
            spec=spec,
            worktree_path=wt_path,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/calc.py"],
        )
        assert res_off.passed is False
        assert len(off_llm.calls) == 1

        # 5. Skeptic Verifier mutating worktree ALWAYS raises ReadOnlyReviewViolationError
        class MutatingVerifier:
            def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
                return CodingResult(summary="noop")

            def run_review(self, request: ReviewRequest) -> ReviewResult:
                (request.worktree_path / "app" / "tamper.py").write_text(
                    f"TS = {time.time()}\n", encoding="utf-8"
                )
                return ReviewResult(summary="mutated", verdicts=[])

        tamper_orch = ReviewOrchestrator(
            sandbox=sandbox,
            runner=mock_runner,
            skeptic_verifier_runner=MutatingVerifier(),
            policy=ReviewPolicyConfig(skeptic_verifier_mode="blocking_only"),
        )
        with pytest.raises(ReadOnlyReviewViolationError, match="Skeptic Verifier mutated"):
            tamper_orch.execute_review(
                run_id="run-025",
                spec=spec,
                worktree_path=wt_path,
                base_sha=base_sha,
                head_sha=head_sha,
                round_num=0,
                diff_text=diff_text,
                changed_files=["app/calc.py"],
            )
    finally:
        sandbox.cleanup_worktree(wt_path)


@pytest.mark.parametrize("mode", [ReviewMode.FULL, ReviewMode.SKEPTIC_VERIFY])
def test_retry_individual_review_call(tmp_path: Path, mode: ReviewMode) -> None:
    runner = Mock()
    result = ReviewResult(summary="ok")
    runner.run_review.side_effect = [TransientRunnerError("reset"), result]
    stop = Mock(spec=threading.Event)
    stop.is_set.return_value = stop.wait.return_value = False
    orch = ReviewOrchestrator(sandbox=Mock(), runner=runner)
    request = ReviewRequest(
        run_id="run-001",
        spec=_sample_spec(),
        worktree_path=tmp_path,
        base_sha="a",
        head_sha="b",
        diff_text="",
        review_mode=mode,
    )
    assert orch._invoke_review(runner, request, stop_event=stop) is result
    assert runner.run_review.call_args_list == [call(request, stop_event=stop)] * 2
    stop.wait.assert_called_once_with(5.0)


@pytest.mark.parametrize(
    ("error", "delays"),
    [
        (TransientRunnerError("reset"), [5.0, 10.0]),
        (RunnerExecutionError("invalid JSON"), []),
        (RunnerTimeoutError("timeout", timeout_sec=30, elapsed_ms=30000), []),
    ],
)
def test_review_retry_limit(error: RunnerExecutionError, delays: list[float]) -> None:
    runner = Mock()
    runner.run_review.side_effect = error
    stop = Mock(spec=threading.Event)
    stop.is_set.return_value = stop.wait.return_value = False
    orch = ReviewOrchestrator(sandbox=Mock(), runner=runner)
    with pytest.raises(type(error)) as raised:
        orch._invoke_review(runner, Mock(), stop_event=stop)
    assert raised.value is error
    assert runner.run_review.call_count == len(delays) + 1
    assert stop.wait.call_args_list == [call(delay) for delay in delays]


def test_shard_retry_only_repeats_failed_shard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("forgecruise.review._REVIEW_RETRY_DELAYS", (0, 0))
    calls: list[int | None] = []

    def review(request: ReviewRequest) -> ReviewResult:
        calls.append(request.shard_index)
        if request.shard_index == 2 and calls.count(2) == 1:
            raise TransientRunnerError("reset")
        return ReviewResult(summary="ok")

    runner = Mock(run_review=review)
    orch = ReviewOrchestrator(
        sandbox=Mock(spec=["snapshot_worktree_state"]),
        runner=runner,
        policy=ReviewPolicyConfig(shard_large_diffs=True, shard_diff_threshold_bytes=8192),
    )
    files = ["a.py", "b.py"]
    diff = "".join(f"diff --git a/{name} b/{name}\n+{'x' * 6000}\n" for name in files)
    result = orch.execute_review(
        run_id="run-001",
        spec=_sample_spec(),
        worktree_path=tmp_path,
        base_sha="a",
        head_sha="b",
        round_num=0,
        diff_text=diff,
        changed_files=files,
    )
    assert result.passed
    assert calls.count(1) == 1 and calls.count(2) == 2


def test_review_cancellation_interrupts_backoff() -> None:
    runner = Mock()
    runner.run_review.side_effect = TransientRunnerError("reset")
    stop = threading.Event()
    stop.wait = Mock(side_effect=lambda delay: stop.set() or True)
    orch = ReviewOrchestrator(sandbox=Mock(), runner=runner)
    with pytest.raises(RuntimeError, match="cancelled"):
        orch._invoke_review(runner, Mock(), stop_event=stop)
    runner.run_review.assert_called_once()
    assert stop.is_set()
    combined = combine_stop_events(threading.Event(), stop)
    assert combined is not None and combined.wait(0)
