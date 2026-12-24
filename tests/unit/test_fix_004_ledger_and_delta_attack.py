"""Comprehensive unit & adversarial regression tests for FIX-004."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from forgecruise.config import ReviewPolicyConfig, load_config, specs_root_path
from forgecruise.engine import WorkflowEngine
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CodeAnchor,
    CodingRequest,
    CodingResult,
    FindingDisposition,
    FindingSeverity,
    FindingVerificationVerdict,
    LedgerResolutionVerdict,
    Lesson,
    NeedsHumanGate,
    ReviewCompletionStatus,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    ReviewScopePolicy,
    RunPhase,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.review import (
    ReadOnlyReviewViolationError,
    ReviewOrchestrator,
    apply_ledger_audit_resolutions,
    build_issue_ledger,
    enforce_frozen_delta_scope,
    evaluate_convergence_progress,
    verify_code_anchor,
)
from forgecruise.runners._protocol import RunnerExecutionError, build_review_prompt
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        text=True,
    ).strip()


def _spec(allowed_paths: list[str] | None = None) -> SpecContract:
    return SpecContract(
        id="FIX-004",
        slug="ledger-audit-delta-attack",
        title="Split Round >= 1 review and convergence guard",
        kind=SpecKind.FIX,
        status=SpecStatus.ACTIVE,
        target_branch="main",
        allowed_paths=allowed_paths or ["app/"],
        body_markdown="## Goal\nVerify anchored closure and catch delta regressions.\n",
    )


def _blocker(
    *,
    fid: str = "run-1-full-r0-f1",
    round_num: int = 0,
    file_path: str | None = "app/local.py",
    line: int | None = 2,
    title: str = "Missing merge lock",
    detail: str = "Original premise: concurrent merge corrupts branch ref.",
    evidence_trace: str = "app/local.py:2 -> merge() -> ref race",
    origin_finding_id: str | None = None,
    changed_anchor: CodeAnchor | None = None,
    impact_anchor: CodeAnchor | None = None,
    severity: FindingSeverity = FindingSeverity.BLOCKER,
) -> ReviewFinding:
    return ReviewFinding(
        id=fid,
        run_id="run-1",
        round_num=round_num,
        severity=severity,
        category="correctness",
        file_path=file_path,
        line=line,
        title=title,
        detail=detail,
        evidence_trace=evidence_trace,
        origin_finding_id=origin_finding_id,
        changed_anchor=changed_anchor,
        impact_anchor=impact_anchor,
    )


# ---------------------------------------------------------------------------
# 1. Explicit Tri-State Review Completion & Anchored LEDGER_AUDIT Matrix
# ---------------------------------------------------------------------------


def test_review_result_tri_state_completion_never_passes_when_incomplete_or_failed() -> None:
    assert ReviewResult(summary="ok", findings=[]).passed is True
    assert (
        ReviewResult(
            summary="incomplete",
            findings=[],
            completion_status=ReviewCompletionStatus.INCOMPLETE,
            incomplete_reason="truncated stream",
        ).passed
        is False
    )
    assert (
        ReviewResult(
            summary="failed",
            findings=[],
            completion_status=ReviewCompletionStatus.FAILED,
            incomplete_reason="malformed JSON",
        ).passed
        is False
    )

    # build_issue_ledger strictly respects FindingDisposition.ACTIVE
    downgraded = _blocker(fid="f-oos").model_copy(
        update={"disposition": FindingDisposition.DOWNGRADED_OUT_OF_SCOPE}
    )
    refuted = _blocker(fid="f-ref").model_copy(
        update={"disposition": FindingDisposition.REFUTED_BY_VERIFIER}
    )
    active = _blocker(fid="f-act")
    assert [f.id for f in build_issue_ledger([downgraded, refuted, active])] == ["f-act"]


def test_ledger_audit_fail_closed_matrix_and_prev_deletion_verification(temp_repo: Path) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, _base = sandbox.prepare_worktree("FIX-004", "fc/FIX-004-la", "main")
    try:
        (wt / "app" / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8"
        )
        (wt / "app" / "legacy.py").write_text(
            "def unsafe_delete() -> None:\n    branch_force_delete()\n", encoding="utf-8"
        )
        (wt / "app" / "untouched.py").write_text("KEEP = True\n", encoding="utf-8")
        prev_sha = sandbox.commit_all(wt, "feat: initial")

        (wt / "app" / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
        )
        (wt / "app" / "legacy.py").unlink()
        head_sha = sandbox.commit_all(wt, "fix: repair add and delete legacy.py")
        delta_diff, _ = sandbox.get_diff_between(wt, prev_sha, head_sha)

        f_calc = _blocker(
            fid="run-1-r0-f1",
            file_path="app/calc.py",
            line=2,
            title="Wrong subtraction operator",
            detail="Original premise: returns a - b.",
        )
        f_legacy = _blocker(
            fid="run-1-r0-f2",
            file_path="app/legacy.py",
            line=2,
            title="Unsafe delete call",
            detail="Original premise: calls branch_force_delete.",
        )

        # (a) Valid head anchor + valid prev deletion anchor -> 0 retained!
        retained, _notes, err = apply_ledger_audit_resolutions(
            [f_calc, f_legacy],
            [
                LedgerResolutionVerdict(
                    finding_id="run-1-r0-f1",
                    status="resolved",
                    rationale="Replaced subtraction with addition on line 2.",
                    anchors=[
                        CodeAnchor(
                            side="head",
                            file_path="app/calc.py",
                            start_line=2,
                            end_line=2,
                            quote="return a + b",
                        )
                    ],
                ),
                LedgerResolutionVerdict(
                    finding_id="run-1-r0-f2",
                    status="resolved",
                    rationale="Removed legacy unsafe_delete module completely.",
                    anchors=[
                        CodeAnchor(
                            side="prev",
                            file_path="app/legacy.py",
                            start_line=2,
                            end_line=2,
                            quote="branch_force_delete()",
                        )
                    ],
                ),
            ],
            sandbox=sandbox,
            worktree_path=wt,
            head_sha=head_sha,
            prev_head_sha=prev_sha,
            delta_diff_text=delta_diff,
            round_num=1,
        )
        assert err is None
        assert retained == []

        # (b) Omitted ID -> retained blocking without overwriting original premise
        retained_omit, _, err_omit = apply_ledger_audit_resolutions(
            [f_calc],
            [],
            sandbox=sandbox,
            worktree_path=wt,
            head_sha=head_sha,
            prev_head_sha=prev_sha,
            delta_diff_text=delta_diff,
            round_num=1,
        )
        assert err_omit is None
        assert len(retained_omit) == 1
        assert retained_omit[0].severity == FindingSeverity.BLOCKER
        assert retained_omit[0].detail == f_calc.detail
        assert retained_omit[0].origin_finding_id == f_calc.id

        # (c) Duplicate/conflicting ID -> protocol error preserving ALL open blockers
        retained_dup, _, err_dup = apply_ledger_audit_resolutions(
            [f_calc, f_legacy],
            [
                LedgerResolutionVerdict(finding_id="run-1-r0-f1", status="resolved", rationale="x"),
                LedgerResolutionVerdict(
                    finding_id="run-1-r0-f1", status="unresolved", rationale="y"
                ),
            ],
            sandbox=sandbox,
            worktree_path=wt,
            head_sha=head_sha,
            prev_head_sha=prev_sha,
            delta_diff_text=delta_diff,
            round_num=1,
        )
        assert err_dup is not None and "duplicate" in err_dup.lower()
        assert len(retained_dup) == 2

        # (d) Unknown ID -> protocol error preserving ALL open blockers
        retained_unk, _, err_unk = apply_ledger_audit_resolutions(
            [f_calc],
            [LedgerResolutionVerdict(finding_id="run-1-r0-f99", status="resolved", rationale="x")],
            sandbox=sandbox,
            worktree_path=wt,
            head_sha=head_sha,
            prev_head_sha=prev_sha,
            delta_diff_text=delta_diff,
            round_num=1,
        )
        assert err_unk is not None and "unknown" in err_unk.lower()
        assert len(retained_unk) == 1

        # (e) Blank rationale, missing anchor, quote mismatch, and un-deleted prev anchor fail
        bad_verdicts = [
            LedgerResolutionVerdict(
                finding_id="run-1-r0-f1",
                status="resolved",
                rationale="   ",
                anchors=[
                    CodeAnchor(
                        side="head",
                        file_path="app/calc.py",
                        start_line=2,
                        end_line=2,
                        quote="return a + b",
                    )
                ],
            ),
            LedgerResolutionVerdict(
                finding_id="run-1-r0-f1",
                status="resolved",
                rationale="Fixed without anchor",
                anchors=[],
            ),
            LedgerResolutionVerdict(
                finding_id="run-1-r0-f1",
                status="resolved",
                rationale="Claimed wrong quote",
                anchors=[
                    CodeAnchor(
                        side="head",
                        file_path="app/calc.py",
                        start_line=2,
                        end_line=2,
                        quote="return a * b",
                    )
                ],
            ),
            LedgerResolutionVerdict(
                finding_id="run-1-r0-f1",
                status="resolved",
                rationale="Line out of bounds",
                anchors=[
                    CodeAnchor(
                        side="head",
                        file_path="app/calc.py",
                        start_line=99,
                        end_line=99,
                        quote="return a + b",
                    )
                ],
            ),
            LedgerResolutionVerdict(
                finding_id="run-1-r0-f1",
                status="resolved",
                rationale="Prev anchor on untouched line still in head",
                anchors=[
                    CodeAnchor(
                        side="prev",
                        file_path="app/untouched.py",
                        start_line=1,
                        end_line=1,
                        quote="KEEP = True",
                    )
                ],
            ),
        ]
        for bad in bad_verdicts:
            ret, _, proto_err = apply_ledger_audit_resolutions(
                [f_calc],
                [bad],
                sandbox=sandbox,
                worktree_path=wt,
                head_sha=head_sha,
                prev_head_sha=prev_sha,
                delta_diff_text=delta_diff,
                round_num=1,
            )
            assert proto_err is None
            assert len(ret) == 1
            assert ret[0].severity == FindingSeverity.BLOCKER
            assert ret[0].detail == f_calc.detail

        # (f) Directory (Git tree) path MUST fail closed via `git cat-file blob`
        assert sandbox.read_pinned_file_lines(wt, head_sha, "app") is None
        assert sandbox.read_pinned_file_lines(wt, prev_sha, "app") is None
        dir_anchor_tree = CodeAnchor(
            side="head",
            file_path="app",
            start_line=1,
            end_line=1,
            quote="tree",
        )
        dir_anchor_child = CodeAnchor(
            side="head",
            file_path="app",
            start_line=1,
            end_line=5,
            quote="calc.py",
        )
        ok_tree, _ = verify_code_anchor(
            dir_anchor_tree,
            sandbox=sandbox,
            worktree_path=wt,
            head_sha=head_sha,
            prev_head_sha=prev_sha,
        )
        ok_child, _ = verify_code_anchor(
            dir_anchor_child,
            sandbox=sandbox,
            worktree_path=wt,
            head_sha=head_sha,
            prev_head_sha=prev_sha,
        )
        assert ok_tree is False
        assert ok_child is False
        ret_dir, _, err_dir = apply_ledger_audit_resolutions(
            [f_calc],
            [
                LedgerResolutionVerdict(
                    finding_id="run-1-r0-f1",
                    status="resolved",
                    rationale="Citing directory tree listing instead of file.",
                    anchors=[dir_anchor_tree, dir_anchor_child],
                )
            ],
            sandbox=sandbox,
            worktree_path=wt,
            head_sha=head_sha,
            prev_head_sha=prev_sha,
            delta_diff_text=delta_diff,
            round_num=1,
        )
        assert err_dir is None
        assert len(ret_dir) == 1
        assert ret_dir[0].severity == FindingSeverity.BLOCKER
    finally:
        sandbox.cleanup_worktree(wt)


def test_retained_unresolved_ledger_obligations_survive_skeptic_and_dedupe_and_malformed_json(
    temp_repo: Path,
) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    spec = _spec()
    wt, base_sha = sandbox.prepare_worktree(spec.id, "fc/FIX-004-survive", "main")
    try:
        (wt / "app" / "core.py").write_text("X = 1\n", encoding="utf-8")
        sha_r0 = sandbox.commit_all(wt, "feat: r0")
        (wt / "app" / "core.py").write_text("X = 2\n", encoding="utf-8")
        sha_r1 = sandbox.commit_all(wt, "fix: r1")
        diff_r1 = sandbox.get_diff(wt, base_sha)

        prior = _blocker(
            fid="run-s-full-r0-f1",
            file_path="app/core.py",
            line=1,
            title="Critical lock bug",
            detail="Original lock bug premise.",
        )

        # Skeptic tries to refute all candidates; DELTA_ATTACK emits dup + 1 new false positive
        skeptic_seen_ids: list[str] = []

        def _handler(req: ReviewRequest) -> ReviewResult:
            if req.review_mode == ReviewMode.LEDGER_AUDIT:
                return ReviewResult(
                    summary="Still unresolved.",
                    ledger_resolutions=[
                        LedgerResolutionVerdict(
                            finding_id=prior.id,
                            status="unresolved",
                            rationale="Lock still missing.",
                            still_blocking_detail="Still unlocked",
                        )
                    ],
                )
            if req.review_mode == ReviewMode.DELTA_ATTACK:
                # Must receive ZERO prior findings!
                assert req.prior_findings == []
                return ReviewResult(
                    summary="Delta attack found 2 items.",
                    findings=[
                        _blocker(
                            fid="raw-1",
                            round_num=1,
                            file_path="app/core.py",
                            line=1,
                            title="Critical lock bug",
                            detail="Duplicate of retained ledger bug.",
                        ),
                        _blocker(
                            fid="raw-2",
                            round_num=1,
                            file_path="app/core.py",
                            line=1,
                            title="Speculative new false positive",
                            detail="Will be refuted by Skeptic.",
                        ),
                    ],
                )
            if req.review_mode == ReviewMode.SKEPTIC_VERIFY:
                skeptic_seen_ids.extend(f.id for f in req.prior_findings)
                return ReviewResult(
                    summary="Refuted all candidates.",
                    verdicts=[
                        FindingVerificationVerdict(
                            finding_id=f.id,
                            confirmed=False,
                            rationale="Attempted refutation.",
                        )
                        for f in req.prior_findings
                    ],
                )
            return ReviewResult(summary="clean")

        runner = MockRunner({spec.id: MockScenario(review_handler=_handler)})
        orch = ReviewOrchestrator(
            sandbox=sandbox,
            runner=runner,
            policy=ReviewPolicyConfig(
                scope_policy=ReviewScopePolicy.FROZEN_DELTA,
                skeptic_verifier_mode="blocking_only",
            ),
        )
        res = orch.execute_review(
            run_id="run-s",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=sha_r1,
            round_num=1,
            stage="full",
            diff_text=diff_r1,
            changed_files=["app/core.py"],
            prev_head_sha=sha_r0,
            prior_findings=[prior],
        )
        # Skeptic only saw newly discovered DELTA_ATTACK finding, NEVER retained ledger item!
        assert skeptic_seen_ids == ["run-s-full-r1-f1"]
        assert res.passed is False
        active_blockers = build_issue_ledger(res.findings)
        assert len(active_blockers) == 1
        assert active_blockers[0].title == "Critical lock bug"
        assert active_blockers[0].detail == "Original lock bug premise."
        assert active_blockers[0].origin_finding_id == prior.id

        # Malformed JSON / RunnerExecutionError in LEDGER_AUDIT preserves open blockers fail-closed
        def _malformed_handler(req: ReviewRequest) -> ReviewResult:
            if req.review_mode == ReviewMode.LEDGER_AUDIT:
                raise RunnerExecutionError("Runner did not emit valid ledger audit JSON")
            return ReviewResult(summary="should not run")

        bad_orch = ReviewOrchestrator(
            sandbox=sandbox,
            runner=MockRunner({spec.id: MockScenario(review_handler=_malformed_handler)}),
        )
        bad_res = bad_orch.execute_review(
            run_id="run-bad",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=sha_r1,
            round_num=1,
            stage="full",
            diff_text=diff_r1,
            changed_files=["app/core.py"],
            prev_head_sha=sha_r0,
            prior_findings=[prior],
        )
        assert bad_res.passed is False
        assert bad_res.completion_status == ReviewCompletionStatus.FAILED
        assert bad_res.incomplete_reason and "LEDGER_AUDIT" in bad_res.incomplete_reason
        assert len(build_issue_ledger(bad_res.findings)) == 1
        assert bad_res.findings[0].detail == prior.detail

        # Empty frozen_ledger skips LEDGER_AUDIT cleanly and still runs DELTA_ATTACK
        empty_runner = MockRunner()
        empty_orch = ReviewOrchestrator(sandbox=sandbox, runner=empty_runner)
        empty_res = empty_orch.execute_review(
            run_id="run-empty-ledger",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=sha_r1,
            round_num=1,
            stage="full",
            diff_text=diff_r1,
            changed_files=["app/core.py"],
            prev_head_sha=sha_r0,
            prior_findings=[],
        )
        assert empty_res.passed is True
        assert [c.review_mode for c in empty_runner.review_calls] == [ReviewMode.DELTA_ATTACK]

        # Read-only worktree mutation guard triggers on LEDGER_AUDIT and DELTA_ATTACK
        class _MutatingOnModeRunner(MockRunner):
            def __init__(self, target_mode: ReviewMode) -> None:
                super().__init__()
                self.target_mode = target_mode

            def run_review(self, request: ReviewRequest) -> ReviewResult:
                if request.review_mode == self.target_mode:
                    (request.worktree_path / "app" / "tamper.py").write_text("X=1\n")
                return super().run_review(request)

        for mode in (ReviewMode.LEDGER_AUDIT, ReviewMode.DELTA_ATTACK):
            tamper_file = wt / "app" / "tamper.py"
            if tamper_file.exists():
                tamper_file.unlink()
            rogue_orch = ReviewOrchestrator(sandbox=sandbox, runner=_MutatingOnModeRunner(mode))
            with pytest.raises(ReadOnlyReviewViolationError, match="mutated read-only worktree"):
                rogue_orch.execute_review(
                    run_id=f"run-tamper-{mode.value}",
                    spec=spec,
                    worktree_path=wt,
                    base_sha=base_sha,
                    head_sha=sha_r1,
                    round_num=1,
                    stage="full",
                    diff_text=diff_r1,
                    changed_files=["app/core.py"],
                    prev_head_sha=sha_r0,
                    prior_findings=[prior],
                )
            if tamper_file.exists():
                tamper_file.unlink()
    finally:
        sandbox.cleanup_worktree(wt)


# ---------------------------------------------------------------------------
# 2. DELTA_ATTACK Dual-Anchor Matrix (modeled on verified f5f000a regressions)
# ---------------------------------------------------------------------------


def test_delta_attack_f5f000a_regressions_dual_anchors_and_spoofed_origin_rejection(
    temp_repo: Path,
) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, _base = sandbox.prepare_worktree("FIX-004", "fc/FIX-004-f5f000a", "main")
    try:
        (wt / "app" / "hosts").mkdir(parents=True, exist_ok=True)
        (wt / "app" / "engine").mkdir(parents=True, exist_ok=True)
        # Round-0 state
        (wt / "app" / "hosts" / "local.py").write_text(
            "def delete_source_branch(branch: str, expected_sha: str) -> None:\n"
            "    run_git(['update-ref', '-d', f'refs/heads/{branch}', expected_sha])\n",
            encoding="utf-8",
        )
        (wt / "app" / "engine" / "merge_queue.py").write_text(
            "def accept_external_merge(pr_head: str, expected_head: str) -> bool:\n"
            "    return pr_head == expected_head\n",
            encoding="utf-8",
        )
        (wt / "app" / "engine" / "caller_reconciler.py").write_text(
            "from app.engine.merge_queue import accept_external_merge\n\n"
            "def reconcile_merged(pr_head: str, expected_head: str) -> bool:\n"
            "    return accept_external_merge(pr_head, expected_head)\n",
            encoding="utf-8",
        )
        prev_sha = sandbox.commit_all(wt, "feat: round 0 baseline")

        # Round-1 repair commit modeled on f5f000a introducing BOTH verified blocking regressions:
        # 1) unconditional `git branch -D` race in hosts/local.py
        # 2) unverified MERGED branch/head acceptance in merge_queue.py (breaks untouched caller)
        (wt / "app" / "hosts" / "local.py").write_text(
            "def delete_source_branch(branch: str, expected_sha: str) -> None:\n"
            "    _ = expected_sha\n"
            "    run_git(['branch', '-D', branch])\n",
            encoding="utf-8",
        )
        (wt / "app" / "engine" / "merge_queue.py").write_text(
            "def accept_external_merge(pr_head: str, expected_head: str) -> bool:\n"
            "    _ = (pr_head, expected_head)\n"
            "    return True\n",
            encoding="utf-8",
        )
        head_sha = sandbox.commit_all(wt, "fix: f5f000a-style round-1 repair")
        delta_diff, delta_files = sandbox.get_diff_between(wt, prev_sha, head_sha)
        assert delta_files == ["app/engine/merge_queue.py", "app/hosts/local.py"]

        # Verify DELTA_ATTACK prompt carries ZERO ledger text, ZERO lessons, ZERO confirmation bias
        attack_prompt = build_review_prompt(
            ReviewRequest(
                run_id="run-f5f000a",
                spec=_spec(),
                worktree_path=wt,
                base_sha=prev_sha,
                prev_head_sha=prev_sha,
                head_sha=head_sha,
                round_num=1,
                diff_text=delta_diff,
                delta_diff_text=delta_diff,
                delta_changed_files=delta_files,
                review_mode=ReviewMode.DELTA_ATTACK,
                prior_findings=[_blocker(title="PRIOR_SECRET_LEDGER_MARKER")],
            )
        )
        assert "PRIOR_SECRET_LEDGER_MARKER" not in attack_prompt
        assert "Frozen Issue Ledger" not in attack_prompt
        assert "Active Engineering Lessons" not in attack_prompt
        assert "Returning `findings: []` is the expected high-signal verdict" not in attack_prompt

        # Findings emitted by DELTA_ATTACK:
        # 1. Direct regression in hosts/local.py (in delta_changed_files) -> ACTIVE
        f_local_race = _blocker(
            fid="f-local",
            round_num=1,
            file_path="app/hosts/local.py",
            line=3,
            title="Unconditional git branch -D source-deletion race",
            detail="Deletes branch without CAS expected_sha guard.",
            evidence_trace="app/hosts/local.py:3 -> branch -D -> deletes concurrent commits",
        )
        # 2. Direct regression in engine/merge_queue.py (in delta_changed_files) -> ACTIVE
        f_merge_unverified = _blocker(
            fid="f-mq",
            round_num=1,
            file_path="app/engine/merge_queue.py",
            line=3,
            title="Unverified MERGED branch/head acceptance",
            detail="Always returns True without verifying pr_head == expected_head.",
            evidence_trace="app/engine/merge_queue.py:3 -> return True -> accepts mismatched head",
        )
        # 3. Untouched caller WITH verified dual anchors + evidence_trace -> ACTIVE!
        f_caller_valid = _blocker(
            fid="f-caller-ok",
            round_num=1,
            file_path="app/engine/caller_reconciler.py",
            line=4,
            title="Reconciler accepts mismatched external merge head",
            detail="accept_external_merge now unconditionally returns True.",
            evidence_trace=(
                "app/engine/merge_queue.py:3 returns True -> "
                "app/engine/caller_reconciler.py:4 reconcile_merged() archives unverified merge"
            ),
            changed_anchor=CodeAnchor(
                side="head",
                file_path="app/engine/merge_queue.py",
                start_line=3,
                end_line=3,
                quote="return True",
            ),
            impact_anchor=CodeAnchor(
                side="head",
                file_path="app/engine/caller_reconciler.py",
                start_line=4,
                end_line=4,
                quote="return accept_external_merge(pr_head, expected_head)",
            ),
        )
        # 4. Untouched caller WITHOUT dual anchors + spoofed origin_finding_id -> DOWNGRADED!
        f_caller_spoofed = _blocker(
            fid="f-caller-spoof",
            round_num=1,
            file_path="app/engine/caller_reconciler.py",
            line=3,
            title="Spoofed untouched caller finding",
            detail="Tries to bypass scope via spoofed origin_finding_id.",
            origin_finding_id="run-1-r0-f1",
        )
        # 5. Untouched caller with STALE changed_anchor (line not in delta hunk) -> DOWNGRADED!
        f_caller_stale = _blocker(
            fid="f-caller-stale",
            round_num=1,
            file_path="app/engine/caller_reconciler.py",
            line=4,
            title="Stale anchor finding",
            detail="changed_anchor cites unmodified line 1.",
            evidence_trace="stale trace",
            changed_anchor=CodeAnchor(
                side="head",
                file_path="app/engine/merge_queue.py",
                start_line=1,
                end_line=1,
                quote="def accept_external_merge(pr_head: str, expected_head: str) -> bool:",
            ),
            impact_anchor=CodeAnchor(
                side="head",
                file_path="app/engine/caller_reconciler.py",
                start_line=4,
                end_line=4,
                quote="return accept_external_merge(pr_head, expected_head)",
            ),
        )
        # 6. Blanket fileless finding -> DOWNGRADED!
        f_fileless = _blocker(
            fid="f-fileless",
            round_num=1,
            file_path=None,
            line=None,
            title="Blanket fileless gripe",
            detail="No file cited.",
        )

        scoped = enforce_frozen_delta_scope(
            [
                f_local_race,
                f_merge_unverified,
                f_caller_valid,
                f_caller_spoofed,
                f_caller_stale,
                f_fileless,
            ],
            ledger=[_blocker(fid="run-1-r0-f1", file_path=None, line=None)],
            delta_changed_files=delta_files,
            review_mode=ReviewMode.DELTA_ATTACK,
            sandbox=sandbox,
            worktree_path=wt,
            head_sha=head_sha,
            prev_head_sha=prev_sha,
            delta_diff_text=delta_diff,
        )
        by_id = {f.id: f for f in scoped}

        assert by_id["f-local"].disposition == FindingDisposition.ACTIVE
        assert by_id["f-local"].severity == FindingSeverity.BLOCKER

        assert by_id["f-mq"].disposition == FindingDisposition.ACTIVE
        assert by_id["f-mq"].severity == FindingSeverity.BLOCKER

        assert by_id["f-caller-ok"].disposition == FindingDisposition.ACTIVE
        assert by_id["f-caller-ok"].severity == FindingSeverity.BLOCKER

        assert by_id["f-caller-spoof"].disposition == FindingDisposition.DOWNGRADED_OUT_OF_SCOPE
        assert by_id["f-caller-spoof"].severity == FindingSeverity.MINOR
        assert by_id["f-caller-spoof"].origin_finding_id is None
        assert "spoofed origin_finding_id" in by_id["f-caller-spoof"].disposition_reason

        assert by_id["f-caller-stale"].disposition == FindingDisposition.DOWNGRADED_OUT_OF_SCOPE
        assert by_id["f-caller-stale"].severity == FindingSeverity.MINOR

        assert by_id["f-fileless"].disposition == FindingDisposition.DOWNGRADED_OUT_OF_SCOPE
        assert by_id["f-fileless"].severity == FindingSeverity.MINOR

        # Sanity check verify_code_anchor directly on pinned tree
        ok_a, _ = verify_code_anchor(
            f_caller_valid.changed_anchor,  # type: ignore[arg-type]
            sandbox=sandbox,
            worktree_path=wt,
            head_sha=head_sha,
            prev_head_sha=prev_sha,
        )
        assert ok_a is True
    finally:
        sandbox.cleanup_worktree(wt)


# ---------------------------------------------------------------------------
# 3. Convergence & Tree-OID Anti-Stagnation Matrix
# ---------------------------------------------------------------------------


def _build_engine(
    repo: Path,
    store: RuntimeStore,
    runner: MockRunner,
    *,
    max_autofix_rounds: int = 2,
) -> tuple[WorkflowEngine, FilesystemSpecStore]:
    cfg = load_config(repo).model_copy(update={"max_autofix_rounds": max_autofix_rounds})
    spec_store = FilesystemSpecStore(specs_root_path(repo, cfg), repo_root=repo)
    sandbox = GitWorktreeSandbox(repo, protected_paths=cfg.protected_paths)
    host = LocalGitAdapter(repo, store)
    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=runner,
        host=host,
    )
    return engine, spec_store


def test_convergence_a_to_b_to_clean_advances_to_round2_and_merges(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _git(temp_repo, "branch", "feat/a-to-b")
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/hosts_local.py": "def merge() -> str:\n    return 'bug_a'\n"},
                autofix_files_by_round={
                    1: {"app/hosts_local.py": "def merge() -> str:\n    return 'bug_b'\n"},
                    2: {"app/hosts_local.py": "def merge() -> str:\n    return 'clean'\n"},
                },
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            file_path="app/hosts_local.py",
                            line=2,
                            title="Bug A in round 0",
                            detail="Fix bug A.",
                        )
                    ]
                },
                ledger_resolutions_by_round={
                    1: [
                        LedgerResolutionVerdict(
                            finding_id="run-001-converge-r0-f1",
                            status="resolved",
                            rationale="Replaced bug_a with new code.",
                            anchors=[
                                CodeAnchor(
                                    side="head",
                                    file_path="app/hosts_local.py",
                                    start_line=2,
                                    end_line=2,
                                    quote="return 'bug_b'",
                                )
                            ],
                        )
                    ],
                    2: [
                        LedgerResolutionVerdict(
                            finding_id="run-001-converge-r1-f1",
                            status="resolved",
                            rationale="Replaced bug_b with clean implementation.",
                            anchors=[
                                CodeAnchor(
                                    side="head",
                                    file_path="app/hosts_local.py",
                                    start_line=2,
                                    end_line=2,
                                    quote="return 'clean'",
                                )
                            ],
                        )
                    ],
                },
                delta_attack_findings_by_round={
                    1: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            file_path="app/hosts_local.py",
                            line=2,
                            title="Bug B introduced by round-1 repair",
                            detail="Round-1 repair introduced Bug B.",
                            evidence_trace="app/hosts_local.py:2 -> merge() -> returns bug_b",
                        )
                    ],
                    2: [],
                },
            )
        }
    )
    engine, spec_store = _build_engine(temp_repo, runtime_store, runner, max_autofix_rounds=2)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="a-to-b-clean",
        title="Close A, catch B in Round 1, fix B in Round 2",
        target_branch="feat/a-to-b",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED
    assert runs[0].autofix_round == 2
    assert [c.review_mode for c in runner.review_calls] == [
        ReviewMode.FULL,
        ReviewMode.LEDGER_AUDIT,
        ReviewMode.DELTA_ATTACK,
        ReviewMode.LEDGER_AUDIT,
        ReviewMode.DELTA_ATTACK,
    ]


def test_tree_oid_and_zero_change_guards_trip_gate3_before_pr_sync(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _git(temp_repo, "branch", "feat/guards")

    # 1. Zero-change review Auto-Fix trips Gate #3 immediately!
    runner_noop = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/m.py": "VAL = 1\n"},
                autofix_files_by_round={1: {}},  # explicit zero worktree changes!
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            file_path="app/m.py",
                            line=1,
                            title="Must change VAL",
                            detail="Change VAL.",
                        )
                    ]
                },
            )
        }
    )
    engine1, spec_store1 = _build_engine(temp_repo, runtime_store, runner_noop)
    spec1 = spec_store1.create_spec(
        kind=SpecKind.FIX,
        slug="zero-change-autofix",
        title="Zero-change review autofix trips Gate 3",
        target_branch="feat/guards",
        allowed_paths=["app/"],
    )
    spec_store1.mark_ready(spec1.id)
    r1 = engine1.tick(spec_id=spec1.id)[0]
    assert r1.phase == RunPhase.NEEDS_HUMAN
    assert r1.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "zero worktree changes" in r1.status_reason

    # 2. Empty / tree-equivalent commit (HEAD advances via `--allow-empty`, tree OID identical)
    class _EmptyCommitRunner(MockRunner):
        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
            if request.is_autofix and request.round_num == 1:
                _git(
                    request.worktree_path,
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@local",
                    "commit",
                    "--allow-empty",
                    "-m",
                    "empty autofix commit",
                )
                return CodingResult(summary="empty commit")
            return super().run_coding(request, lessons)

    runner_empty = _EmptyCommitRunner(
        {
            "FIX-002": MockScenario(
                initial_files={"app/e.py": "VAL = 1\n"},
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            file_path="app/e.py",
                            line=1,
                            title="Must fix e.py",
                            detail="Fix it.",
                        )
                    ]
                },
            )
        }
    )
    engine2, spec_store2 = _build_engine(temp_repo, runtime_store, runner_empty)
    spec2 = spec_store2.create_spec(
        kind=SpecKind.FIX,
        slug="empty-commit-autofix",
        title="Empty commit trips tree-OID guard before PR sync",
        target_branch="feat/guards",
        allowed_paths=["app/"],
    )
    spec_store2.mark_ready(spec2.id)
    r2 = engine2.tick(spec_id=spec2.id)[0]
    assert r2.phase == RunPhase.NEEDS_HUMAN
    assert r2.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "empty or tree-equivalent commit" in r2.status_reason

    # 3. Tree OID revert A -> B -> A trips Gate #3 immediately before PR sync!
    runner_revert = MockRunner(
        {
            "FIX-003": MockScenario(
                initial_files={"app/osc.py": "STATE = 'A'\n"},
                autofix_files_by_round={
                    1: {"app/osc.py": "STATE = 'B'\n"},
                    2: {"app/osc.py": "STATE = 'A'\n"},  # exact revert to Round-0 tree OID!
                },
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            file_path="app/osc.py",
                            line=1,
                            title="Defect A",
                            detail="Replace A.",
                        )
                    ]
                },
                ledger_resolutions_by_round={
                    1: [
                        LedgerResolutionVerdict(
                            finding_id="run-003-converge-r0-f1",
                            status="resolved",
                            rationale="Changed STATE to B.",
                            anchors=[
                                CodeAnchor(
                                    side="head",
                                    file_path="app/osc.py",
                                    start_line=1,
                                    end_line=1,
                                    quote="STATE = 'B'",
                                )
                            ],
                        )
                    ]
                },
                delta_attack_findings_by_round={
                    1: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            file_path="app/osc.py",
                            line=1,
                            title="Defect B",
                            detail="State B is also broken.",
                        )
                    ]
                },
            )
        }
    )
    engine3, spec_store3 = _build_engine(temp_repo, runtime_store, runner_revert)
    spec3 = spec_store3.create_spec(
        kind=SpecKind.FIX,
        slug="tree-revert-aba",
        title="Tree revert A->B->A trips Gate 3 before PR sync",
        target_branch="feat/guards",
        allowed_paths=["app/"],
    )
    spec_store3.mark_ready(spec3.id)
    r3 = engine3.tick(spec_id=spec3.id)[0]
    assert r3.phase == RunPhase.NEEDS_HUMAN
    assert r3.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "A -> B -> A tree oscillation" in r3.status_reason
    # Round 2 review MUST NOT have executed because tree-OID guard tripped before PR sync/review
    assert all(call.round_num < 2 for call in runner_revert.review_calls)


def test_max_autofix_rounds_budget_exhaustion_matrix(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _git(temp_repo, "branch", "feat/budget")
    for idx, max_rounds in enumerate((0, 1), start=1):
        spec_id = f"FIX-{idx:03d}"
        runner = MockRunner(
            {
                spec_id: MockScenario(
                    initial_files={"app/b.py": "X = 0\n"},
                    autofix_files_by_round={1: {"app/b.py": "X = 1\n"}},
                    findings_by_round={
                        0: [
                            MockFindingSpec(
                                severity=FindingSeverity.BLOCKER,
                                file_path="app/b.py",
                                line=1,
                                title="Bug A",
                                detail="Fix A.",
                            )
                        ]
                    },
                    delta_attack_findings_by_round={
                        1: [
                            MockFindingSpec(
                                severity=FindingSeverity.BLOCKER,
                                file_path="app/b.py",
                                line=1,
                                title="Bug B",
                                detail="Fix B.",
                            )
                        ]
                    },
                )
            }
        )
        engine, spec_store = _build_engine(
            temp_repo, runtime_store, runner, max_autofix_rounds=max_rounds
        )
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug=f"budget-{max_rounds}",
            title=f"Exhaust max_autofix_rounds={max_rounds}",
            target_branch="feat/budget",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(spec.id)
        run = engine.tick(spec_id=spec.id)[0]
        assert run.phase == RunPhase.NEEDS_HUMAN
        assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert run.autofix_round == max_rounds

    # Finding oscillation A -> B -> A via evaluate_convergence_progress
    ok_aba, reason_aba = evaluate_convergence_progress(
        [1, 1, 1],
        [{"a"}, {"b"}, {"a"}],
        round_prior_ledger_closed=[False, True, True],
    )
    assert ok_aba is False
    assert "identical blocking finding set" in reason_aba
