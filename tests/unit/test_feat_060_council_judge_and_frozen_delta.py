"""FEAT-060: Heterogeneous Council Judge, Round-1+ Frozen-Delta Council, and calibration tests."""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest
from forgecruise.ade.orca import OrcaAgentRunner
from forgecruise.config import (
    CouncilMemberConfig,
    CouncilPolicyConfig,
    HostKind,
    ProjectConfig,
    ReviewPolicyConfig,
    RunnerKind,
)
from forgecruise.council import (
    SEAT_CATALOG,
    BoundCouncilTarget,
    CouncilExecutionPlan,
    CouncilExecutionResult,
    CouncilSeatResult,
    CouncilTriggerReason,
    CouncilVerdict,
    ResolvedCouncilMember,
    compute_engine_council_verdict,
    format_engine_council_comment,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.engine._review_ops import run_convergent_review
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
    ReasoningEffort,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    ReviewScopePolicy,
    RunPhase,
    RunRecord,
    RunStage,
    SkepticExecutionSummary,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.review import (
    ReadOnlyReviewViolationError,
    ReviewOrchestrator,
    apply_ledger_audit_resolutions,
)
from forgecruise.runners._protocol import RunnerTimeoutError, build_review_prompt
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path, *, branches: tuple[str, ...] = ()) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "app").mkdir(parents=True, exist_ok=True)
    (repo / "app" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "app" / "helper.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    for branch in branches:
        _git(repo, "branch", branch)
    return repo


def _ready_spec(
    spec_store: FilesystemSpecStore,
    *,
    spec_id: str = "FEAT-600",
    slug: str = "judge-test",
    target_branch: str = "main",
    allowed_paths: list[str] | None = None,
) -> SpecContract:
    created = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug=slug,
        title=f"Spec {spec_id}",
        spec_id=spec_id,
        target_branch=target_branch,
        spec_review=False,
        allowed_paths=allowed_paths if allowed_paths is not None else ["app/"],
        verify_cmd="true",
    )
    return spec_store.save_spec(created.model_copy(update={"status": SpecStatus.READY}))


def _run_events(store: RuntimeStore, run_id: str) -> list[Any]:
    return [ev for ev in store.list_events() if ev.run_id == run_id]


class _ScriptedRunner:
    """Thread-safe headless test double with explicit `runner_kind`, `model`, and `effort`."""

    def __init__(
        self,
        *,
        runner_kind: str,
        model: str | None = None,
        effort: ReasoningEffort | None = None,
        on_review: Any | None = None,
        on_coding: Any | None = None,
    ) -> None:
        self.runner_kind = runner_kind
        self.model = model
        self.effort = effort
        self.on_review = on_review
        self.on_coding = on_coding
        self.review_calls: list[ReviewRequest] = []
        self.coding_calls: list[tuple[CodingRequest, list[Lesson]]] = []
        self._lock = threading.Lock()

    def run_coding(
        self,
        request: CodingRequest,
        lessons: list[Lesson],
        *,
        stop_event: threading.Event | None = None,
    ) -> CodingResult:
        with self._lock:
            self.coding_calls.append((request, list(lessons)))
        if self.on_coding is not None:
            return self.on_coding(request, lessons, stop_event)
        target = request.worktree_path / "app" / f"change_r{request.round_num}.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"ROUND = {request.round_num}\n", encoding="utf-8")
        return CodingResult(summary=f"coded r{request.round_num}", duration_ms=10)

    def run_review(
        self,
        request: ReviewRequest,
        *,
        stop_event: threading.Event | None = None,
    ) -> ReviewResult:
        with self._lock:
            self.review_calls.append(request)
        if self.on_review is not None:
            return self.on_review(request, stop_event)
        return ReviewResult(summary="clean", findings=[], duration_ms=10)


def _mk_finding(
    fid: str,
    *,
    run_id: str = "run-1",
    round_num: int = 0,
    severity: FindingSeverity = FindingSeverity.MAJOR,
    file_path: str = "app/core.py",
    line: int = 1,
    title: str = "Defect",
    detail: str = "Concrete bug.",
    evidence_trace: str = "app/core.py:1 -> failure",
) -> ReviewFinding:
    return ReviewFinding(
        id=fid,
        run_id=run_id,
        round_num=round_num,
        severity=severity,
        category="correctness",
        file_path=file_path,
        line=line,
        title=title,
        detail=detail,
        evidence_trace=evidence_trace,
    )


def _prepare_commit(repo: Path) -> tuple[GitWorktreeSandbox, str, str, str]:
    sandbox = GitWorktreeSandbox(
        repo,
        protected_paths=[],
        worktrees_root=repo / ".forgecruise" / "state" / "worktrees",
        state_dir=repo / ".forgecruise" / "state",
    )
    base_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "app" / "core.py").write_text("VALUE = 2\n", encoding="utf-8")
    (repo / "app" / "helper.py").write_text("def helper():\n    return 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feat: update core and helper")
    head_sha = _git(repo, "rev-parse", "HEAD")
    diff_text = sandbox.get_diff(repo, base_sha)
    return sandbox, base_sha, head_sha, diff_text


# ======================================================================
# 1. Per-Finding All-Contributor Heterogeneous Council Judge Routing
# ======================================================================


def test_per_finding_all_contributor_judge_routing_two_and_three_models(tmp_path: Path) -> None:
    """Codex-only -> agy, agy-only -> codex, co-reported -> unadjudicated (2) or 3rd model (3)."""
    repo = _init_repo(tmp_path)
    sandbox, base_sha, head_sha, diff_text = _prepare_commit(repo)
    spec = SpecContract(
        id="FEAT-601",
        slug="routing",
        title="Per-finding Judge routing",
        kind=SpecKind.FEAT,
        status=SpecStatus.READY,
        target_branch="main",
        allowed_paths=["app/"],
    )

    f_codex_only = _mk_finding("c-only", file_path="app/core.py", title="Codex only bug")
    f_agy_only = _mk_finding("a-only", file_path="app/helper.py", title="Agy only bug")
    f_shared_a = _mk_finding("sh-a", file_path="app/core.py", line=1, title="Shared null deref")
    f_shared_c = _mk_finding("sh-c", file_path="app/core.py", line=1, title="Shared null deref")

    secret = "ghp_" + ("x" * 24)
    agy_judge_calls: list[ReviewRequest] = []
    codex_judge_calls: list[ReviewRequest] = []

    def _agy_review(req: ReviewRequest, _stop: Any) -> ReviewResult:
        if req.review_mode == ReviewMode.SKEPTIC_VERIFY:
            agy_judge_calls.append(req)
            assert req.model == "Gemini Neon"
            assert req.effort == ReasoningEffort.HIGH
            return ReviewResult(
                summary="agy judge done",
                findings=[],
                verdicts=[
                    FindingVerificationVerdict(
                        finding_id=f.id,
                        confirmed=False,
                        rationale=f"Refuted speculative claim token={secret}",
                    )
                    for f in req.prior_findings
                ],
                duration_ms=10,
            )
        return ReviewResult(summary="agy seat", findings=[f_agy_only, f_shared_a], duration_ms=10)

    def _codex_review(req: ReviewRequest, _stop: Any) -> ReviewResult:
        if req.review_mode == ReviewMode.SKEPTIC_VERIFY:
            codex_judge_calls.append(req)
            assert req.model == "gpt-6.3-astra"
            assert req.effort == ReasoningEffort.MEDIUM
            return ReviewResult(
                summary="codex judge done",
                findings=[],
                verdicts=[
                    FindingVerificationVerdict(
                        finding_id=f.id,
                        confirmed=True,
                        adjusted_severity=FindingSeverity.MINOR,
                        rationale="Downgraded to minor advisory.",
                    )
                    for f in req.prior_findings
                ],
                duration_ms=10,
            )
        return ReviewResult(
            summary="codex seat", findings=[f_codex_only, f_shared_c], duration_ms=10
        )

    agy_runner = _ScriptedRunner(
        runner_kind="antigravity",
        model="Gemini Neon",
        effort=ReasoningEffort.HIGH,
        on_review=_agy_review,
    )
    codex_runner = _ScriptedRunner(
        runner_kind="codex",
        model="gpt-6.3-astra",
        effort=ReasoningEffort.MEDIUM,
        on_review=_codex_review,
    )

    m_agy = ResolvedCouncilMember("antigravity", "Gemini Neon", ReasoningEffort.HIGH, "configured")
    m_codex = ResolvedCouncilMember("codex", "gpt-6.3-astra", ReasoningEffort.MEDIUM, "configured")
    plan_2 = CouncilExecutionPlan(
        trigger=CouncilTriggerReason.PROTECTED_BRANCH,
        effective_mode="blocking",
        seats=2,
        max_parallel_seats=2,
        members=(m_agy, m_codex),
    )
    targets_2 = (
        BoundCouncilTarget("configured", 0, m_agy, agy_runner, "/usr/bin/agy"),
        BoundCouncilTarget("configured", 1, m_codex, codex_runner, "/usr/bin/codex"),
    )

    orch = ReviewOrchestrator(
        sandbox=sandbox,
        runner=codex_runner,
        policy=ReviewPolicyConfig(skeptic_verifier_mode="auto"),
    )
    res_2 = orch.execute_review(
        run_id="run-601-2m",
        spec=spec,
        worktree_path=repo,
        base_sha=base_sha,
        head_sha=head_sha,
        round_num=0,
        diff_text=diff_text,
        changed_files=["app/core.py", "app/helper.py"],
        stage="converge",
        council_plan=plan_2,
        council_member_targets=targets_2,
    )

    # Codex-only judged by Agy; Agy-only judged by Codex; Co-reported preserved unadjudicated!
    assert len(agy_judge_calls) == 1
    assert [f.title for f in agy_judge_calls[0].prior_findings] == ["Codex only bug"]
    assert len(codex_judge_calls) == 1
    assert [f.title for f in codex_judge_calls[0].prior_findings] == ["Agy only bug"]

    by_title = {f.title: f for f in res_2.findings}
    assert by_title["Codex only bug"].disposition == FindingDisposition.REFUTED_BY_VERIFIER
    assert by_title["Agy only bug"].severity == FindingSeverity.MINOR
    assert by_title["Agy only bug"].original_severity == FindingSeverity.MAJOR
    assert by_title["Shared null deref"].disposition == FindingDisposition.ACTIVE
    assert by_title["Shared null deref"].severity == FindingSeverity.MAJOR

    summary = res_2.skeptic_summary
    assert summary is not None
    assert summary.invoked is True
    assert summary.completed is True
    assert summary.candidate_count == 3
    assert summary.unchanged_confirmed_count == 0
    assert summary.severity_reduced_count == 1
    assert summary.refuted_count == 1
    assert summary.unadjudicated_count == 1
    # Mixed batches NEVER invent a single synthetic verifier identity!
    assert summary.verifier_identity is None
    assert len(summary.batches) == 2
    assert {b.verifier_identity.runner_kind for b in summary.batches} == {"antigravity", "codex"}
    # Redaction enforced in rationales and logs
    assert secret not in res_2.output_log
    assert all(secret not in rat for rat in summary.verdict_rationales.values())

    # Now add a 3rd distinct model (codex / gpt-6.4-pro): co-reported finding IS judged!
    third_calls: list[ReviewRequest] = []

    def _third_review(req: ReviewRequest, _stop: Any) -> ReviewResult:
        if req.review_mode == ReviewMode.SKEPTIC_VERIFY:
            third_calls.append(req)
            assert req.model == "gpt-6.4-pro"
            assert req.effort == ReasoningEffort.XHIGH
            return ReviewResult(
                summary="3rd judge confirmed",
                findings=[],
                verdicts=[
                    FindingVerificationVerdict(
                        finding_id=f.id,
                        confirmed=True,
                        rationale="Confirmed real deref.",
                    )
                    for f in req.prior_findings
                ],
                duration_ms=10,
            )
        return ReviewResult(summary="3rd seat clean", findings=[], duration_ms=10)

    third_runner = _ScriptedRunner(
        runner_kind="codex",
        model="gpt-6.4-pro",
        effort=ReasoningEffort.XHIGH,
        on_review=_third_review,
    )
    m_third = ResolvedCouncilMember("codex", "gpt-6.4-pro", ReasoningEffort.XHIGH, "configured")
    plan_3 = CouncilExecutionPlan(
        trigger=CouncilTriggerReason.PROTECTED_BRANCH,
        effective_mode="blocking",
        seats=3,
        max_parallel_seats=3,
        members=(m_agy, m_codex, m_third),
    )
    targets_3 = (
        *targets_2,
        BoundCouncilTarget("configured", 2, m_third, third_runner, "/usr/bin/codex"),
    )
    res_3 = orch.execute_review(
        run_id="run-601-3m",
        spec=spec,
        worktree_path=repo,
        base_sha=base_sha,
        head_sha=head_sha,
        round_num=0,
        diff_text=diff_text,
        changed_files=["app/core.py", "app/helper.py"],
        stage="converge",
        council_plan=plan_3,
        council_member_targets=targets_3,
    )
    assert len(third_calls) == 1
    assert [f.title for f in third_calls[0].prior_findings] == ["Shared null deref"]
    assert res_3.skeptic_summary is not None
    assert res_3.skeptic_summary.unchanged_confirmed_count == 1
    assert res_3.skeptic_summary.severity_reduced_count == 1
    assert res_3.skeptic_summary.refuted_count == 1
    assert res_3.skeptic_summary.unadjudicated_count == 0


def test_failed_seat_not_counted_as_contributor_and_forced_modes_enforce_independence(
    tmp_path: Path,
) -> None:
    """Failed seats never count as reporters; blocking_only/all still forbid same-model Judge."""
    repo = _init_repo(tmp_path)
    sandbox, base_sha, head_sha, diff_text = _prepare_commit(repo)
    spec = SpecContract(
        id="FEAT-602",
        slug="failed-seat-and-modes",
        title="Independence in forced modes",
        kind=SpecKind.FEAT,
        status=SpecStatus.READY,
        target_branch="main",
        allowed_paths=["app/"],
    )

    f1 = _mk_finding("f1", file_path="app/core.py", title="Reported by agy")
    f_failed_dup = _mk_finding("f1-err", file_path="app/core.py", title="Reported by agy")

    m_agy = ResolvedCouncilMember("antigravity", "Gemini Neon", None, "configured")
    m_codex = ResolvedCouncilMember("codex", "gpt-6.3-astra", None, "configured")
    plan = CouncilExecutionPlan(
        trigger=CouncilTriggerReason.PROTECTED_BRANCH,
        effective_mode="blocking",
        seats=2,
        max_parallel_seats=2,
        members=(m_agy, m_codex),
    )
    seat_ok = CouncilSeatResult(
        seat_index=1,
        charter=SEAT_CATALOG[0],
        runner_name="antigravity",
        requested_model="Gemini Neon",
        status="ok",
        review_result=ReviewResult(summary="ok", findings=[f1]),
        executed_runner_name="antigravity",
        executed_model="Gemini Neon",
    )
    # Failed seat carrying a stale review_result must NEVER be counted as a contributor!
    seat_failed = CouncilSeatResult(
        seat_index=2,
        charter=SEAT_CATALOG[1],
        runner_name="codex",
        requested_model="gpt-6.3-astra",
        status="error",
        review_result=ReviewResult(summary="failed", findings=[f_failed_dup]),
        error="crashed",
        executed_runner_name="codex",
        executed_model="gpt-6.3-astra",
    )
    council_res = CouncilExecutionResult(
        plan=plan,
        seat_results=(seat_ok, seat_failed),
        findings=[f1],
        merged_result=ReviewResult(summary="merged", findings=[f1]),
        verdict=CouncilVerdict.DO_NOT_MERGE_RECOMMENDED,
        complete=False,
        duration_ms=20,
    )
    assert council_res.contributors_for_findings([f1]) == (("antigravity", "Gemini Neon"),)

    # Homogeneous single-vendor Council: even blocking_only and all preserve unadjudicated!
    for forced_mode in ("auto", "blocking_only", "all"):
        judge_invoked = False

        def _homog_review(req: ReviewRequest, _stop: Any) -> ReviewResult:
            nonlocal judge_invoked
            if req.review_mode == ReviewMode.SKEPTIC_VERIFY:
                judge_invoked = True
                return ReviewResult(summary="should not run", findings=[], verdicts=[])
            return ReviewResult(
                summary="bug",
                findings=[_mk_finding("h1", file_path="app/core.py", title="Homogeneous finding")],
                duration_ms=5,
            )

        homog_runner = _ScriptedRunner(
            runner_kind="codex", model="gpt-6.3-astra", on_review=_homog_review
        )
        m_same = ResolvedCouncilMember("codex", "gpt-6.3-astra", None, "configured")
        plan_h = CouncilExecutionPlan(
            trigger=CouncilTriggerReason.PROTECTED_BRANCH,
            effective_mode="blocking",
            seats=2,
            max_parallel_seats=2,
            members=(m_same,),
        )
        targets_h = (BoundCouncilTarget("configured", 0, m_same, homog_runner, "/usr/bin/codex"),)
        orch = ReviewOrchestrator(
            sandbox=sandbox,
            runner=homog_runner,
            policy=ReviewPolicyConfig(skeptic_verifier_mode=forced_mode),  # type: ignore[arg-type]
        )
        res = orch.execute_review(
            run_id=f"run-homog-{forced_mode}",
            spec=spec,
            worktree_path=repo,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/core.py"],
            stage="converge",
            council_plan=plan_h,
            council_member_targets=targets_h,
        )
        assert judge_invoked is False
        assert res.passed is False
        assert res.skeptic_summary is not None
        assert res.skeptic_summary.invoked is False
        assert res.skeptic_summary.skip_reason == "same_model"
        assert res.skeptic_summary.unadjudicated_count == 1
        assert "Preserved" in res.output_log

    # Unknown same-runner default model cannot establish independence either!
    unk_invoked = False

    def _unk_review(req: ReviewRequest, _stop: Any) -> ReviewResult:
        nonlocal unk_invoked
        if req.review_mode == ReviewMode.SKEPTIC_VERIFY:
            unk_invoked = True
            return ReviewResult(summary="no", findings=[], verdicts=[])
        return ReviewResult(
            summary="bug",
            findings=[_mk_finding("u1", file_path="app/core.py", title="Unknown model bug")],
            duration_ms=5,
        )

    unk_runner = _ScriptedRunner(runner_kind="codex", model=None, on_review=_unk_review)
    known_same_vendor = _ScriptedRunner(
        runner_kind="codex", model="gpt-6.3-astra", on_review=_unk_review
    )
    m_unk = ResolvedCouncilMember("codex", None, None, "primary")
    plan_unk = CouncilExecutionPlan(
        trigger=CouncilTriggerReason.PROTECTED_BRANCH,
        effective_mode="blocking",
        seats=1,
        max_parallel_seats=1,
        members=(m_unk,),
    )
    orch_unk = ReviewOrchestrator(
        sandbox=sandbox,
        runner=unk_runner,
        skeptic_verifier_runner=known_same_vendor,
        policy=ReviewPolicyConfig(
            skeptic_verifier_mode="blocking_only",
            skeptic_verifier_runner=RunnerKind.CODEX,
            skeptic_verifier_model="gpt-6.3-astra",
        ),
    )
    res_unk = orch_unk.execute_review(
        run_id="run-unk",
        spec=spec,
        worktree_path=repo,
        base_sha=base_sha,
        head_sha=head_sha,
        round_num=0,
        diff_text=diff_text,
        changed_files=["app/core.py"],
        stage="converge",
        council_plan=plan_unk,
        council_member_targets=(BoundCouncilTarget("primary", 0, m_unk, unk_runner, "/bin/codex"),),
    )
    assert unk_invoked is False
    assert res_unk.skeptic_summary is not None
    assert res_unk.skeptic_summary.skip_reason == "unknown_default"

    # Explicit verifier is tried BEFORE council_member_targets; Orca verifier is rejected headless!
    explicit_called: list[str] = []

    def _explicit_ok(req: ReviewRequest, _stop: Any) -> ReviewResult:
        explicit_called.append("explicit")
        return ReviewResult(
            summary="ok",
            findings=[],
            verdicts=[
                FindingVerificationVerdict(
                    finding_id=f.id, confirmed=True, rationale="Verified by explicit judge."
                )
                for f in req.prior_findings
            ],
        )

    def _seat_c(req: ReviewRequest, _stop: Any) -> ReviewResult:
        if req.review_mode == ReviewMode.SKEPTIC_VERIFY:
            explicit_called.append("member_fallback")
            return ReviewResult(summary="fallback", findings=[], verdicts=[])
        return ReviewResult(
            summary="found",
            findings=[_mk_finding("e1", file_path="app/core.py", title="Explicit routing bug")],
        )

    codex_seat = _ScriptedRunner(runner_kind="codex", model="gpt-6.3-astra", on_review=_seat_c)
    agy_member = _ScriptedRunner(runner_kind="antigravity", model="Gemini Neon", on_review=_seat_c)
    agy_explicit = _ScriptedRunner(
        runner_kind="antigravity", model="Gemini Carbon", on_review=_explicit_ok
    )
    orch_exp = ReviewOrchestrator(
        sandbox=sandbox,
        runner=codex_seat,
        skeptic_verifier_runner=agy_explicit,
        policy=ReviewPolicyConfig(
            skeptic_verifier_mode="auto",
            skeptic_verifier_runner=RunnerKind.ANTIGRAVITY,
            skeptic_verifier_model="Gemini Carbon",
        ),
    )
    res_exp = orch_exp.execute_review(
        run_id="run-exp",
        spec=spec,
        worktree_path=repo,
        base_sha=base_sha,
        head_sha=head_sha,
        round_num=0,
        diff_text=diff_text,
        changed_files=["app/core.py"],
        stage="converge",
        council_plan=CouncilExecutionPlan(
            trigger=CouncilTriggerReason.PROTECTED_BRANCH,
            effective_mode="blocking",
            seats=1,
            max_parallel_seats=1,
            members=(m_codex, m_agy),
        ),
        council_member_targets=(
            BoundCouncilTarget("configured", 0, m_codex, codex_seat, "/bin/codex"),
            BoundCouncilTarget("configured", 1, m_agy, agy_member, "/bin/agy"),
        ),
    )
    assert explicit_called == ["explicit"]
    assert res_exp.skeptic_summary is not None
    assert res_exp.skeptic_summary.verifier_identity is not None
    assert res_exp.skeptic_summary.verifier_identity.requested_model == "Gemini Carbon"

    # Orca runner is NEVER accepted as a Council Judge binding (headless-only)
    orca_runner = OrcaAgentRunner.__new__(OrcaAgentRunner)
    orch_orca = ReviewOrchestrator(
        sandbox=sandbox,
        runner=codex_seat,
        skeptic_verifier_runner=orca_runner,
        policy=ReviewPolicyConfig(skeptic_verifier_mode="blocking_only"),
    )
    res_orca = orch_orca.execute_review(
        run_id="run-orca",
        spec=spec,
        worktree_path=repo,
        base_sha=base_sha,
        head_sha=head_sha,
        round_num=0,
        diff_text=diff_text,
        changed_files=["app/core.py"],
        stage="converge",
        council_plan=CouncilExecutionPlan(
            trigger=CouncilTriggerReason.PROTECTED_BRANCH,
            effective_mode="blocking",
            seats=1,
            max_parallel_seats=1,
            members=(m_codex,),
        ),
        council_member_targets=(
            BoundCouncilTarget("configured", 0, m_codex, codex_seat, "/bin/codex"),
        ),
    )
    assert res_orca.skeptic_summary is not None
    assert res_orca.skeptic_summary.invoked is False


# ======================================================================
# 2. Strict Verdict Batch Isolation & Fail-Safe Integrity
# ======================================================================


def test_batch_isolation_wrong_batch_duplicate_id_and_partial_timeout(tmp_path: Path) -> None:
    """Wrong-batch verdict ignored, duplicate-ID batch rejected, timeout preserves batch 1."""
    repo = _init_repo(tmp_path)
    sandbox, base_sha, head_sha, diff_text = _prepare_commit(repo)
    spec = SpecContract(
        id="FEAT-603",
        slug="batch-isolation",
        title="Batch isolation",
        kind=SpecKind.FEAT,
        status=SpecStatus.READY,
        target_branch="main",
        allowed_paths=["app/"],
    )
    f_from_codex = _mk_finding(
        "fc1",
        severity=FindingSeverity.BLOCKER,
        file_path="app/core.py",
        title="Codex blocker",
    )
    f_from_agy = _mk_finding(
        "fa1",
        severity=FindingSeverity.MAJOR,
        file_path="app/helper.py",
        title="Agy major",
    )
    m_codex = ResolvedCouncilMember("codex", "gpt-6.3-astra", None, "configured")
    m_agy = ResolvedCouncilMember("antigravity", "Gemini Neon", None, "configured")
    plan = CouncilExecutionPlan(
        trigger=CouncilTriggerReason.PROTECTED_BRANCH,
        effective_mode="blocking",
        seats=2,
        max_parallel_seats=2,
        members=(m_codex, m_agy),
    )

    # Case A: Batch 1 (agy judging codex's blocker) tries to refute Batch 2's finding AND
    # downgrades its own BLOCKER -> MAJOR (still blocking!); Batch 2 (codex judging agy's major)
    # returns duplicate IDs -> entire Batch 2 rejected fail-safe!
    def _codex_case_a(req: ReviewRequest, _stop: Any) -> ReviewResult:
        if req.review_mode == ReviewMode.SKEPTIC_VERIFY:
            fid = req.prior_findings[0].id
            return ReviewResult(
                summary="malformed duplicate",
                findings=[],
                verdicts=[
                    FindingVerificationVerdict(finding_id=fid, confirmed=False, rationale="dup1"),
                    FindingVerificationVerdict(finding_id=fid, confirmed=False, rationale="dup2"),
                ],
            )
        return ReviewResult(summary="c seat", findings=[f_from_codex])

    def _agy_case_a(req: ReviewRequest, _stop: Any) -> ReviewResult:
        if req.review_mode == ReviewMode.SKEPTIC_VERIFY:
            own_id = req.prior_findings[0].id
            # Inject a wrong-batch verdict targeting the OTHER finding (f1 vs f2)
            other_id = own_id[:-1] + ("2" if own_id.endswith("1") else "1")
            return ReviewResult(
                summary="agy judge",
                findings=[],
                verdicts=[
                    FindingVerificationVerdict(
                        finding_id=own_id,
                        confirmed=True,
                        adjusted_severity=FindingSeverity.MAJOR,
                        rationale="Reduced blocker to major.",
                    ),
                    FindingVerificationVerdict(
                        finding_id=other_id,
                        confirmed=False,
                        rationale="Cross-batch tampering attempt!",
                    ),
                ],
            )
        return ReviewResult(summary="a seat", findings=[f_from_agy])

    c_a = _ScriptedRunner(runner_kind="codex", model="gpt-6.3-astra", on_review=_codex_case_a)
    a_a = _ScriptedRunner(runner_kind="antigravity", model="Gemini Neon", on_review=_agy_case_a)
    orch_a = ReviewOrchestrator(
        sandbox=sandbox,
        runner=c_a,
        policy=ReviewPolicyConfig(skeptic_verifier_mode="auto"),
    )
    res_a = orch_a.execute_review(
        run_id="run-iso-a",
        spec=spec,
        worktree_path=repo,
        base_sha=base_sha,
        head_sha=head_sha,
        round_num=0,
        diff_text=diff_text,
        changed_files=["app/core.py", "app/helper.py"],
        stage="converge",
        council_plan=plan,
        council_member_targets=(
            BoundCouncilTarget("configured", 0, m_codex, c_a, "/bin/codex"),
            BoundCouncilTarget("configured", 1, m_agy, a_a, "/bin/agy"),
        ),
    )
    by_title_a = {f.title: f for f in res_a.findings}
    # Blocker -> Major reduction keeps blocking status!
    assert by_title_a["Codex blocker"].severity == FindingSeverity.MAJOR
    assert by_title_a["Codex blocker"].original_severity == FindingSeverity.BLOCKER
    assert compute_engine_council_verdict(complete=True, findings=res_a.findings) == (
        CouncilVerdict.DO_NOT_MERGE_RECOMMENDED
    )
    # Wrong-batch verdict ignored AND duplicate-ID batch rejected -> Agy major preserved!
    assert by_title_a["Agy major"].disposition == FindingDisposition.ACTIVE
    assert by_title_a["Agy major"].severity == FindingSeverity.MAJOR
    assert len(res_a.verdicts) == 1
    assert res_a.skeptic_summary is not None
    assert res_a.skeptic_summary.completed is False
    assert res_a.skeptic_summary.severity_reduced_count == 1
    assert res_a.skeptic_summary.unadjudicated_count == 1
    assert "Ignored out-of-batch verdict" in res_a.output_log
    assert "Malformed Judge batch rejected" in res_a.output_log

    # Case B: Batch 1 refutes codex's finding; Batch 2 times out -> Batch 1 verdict preserved,
    # Batch 2 candidate preserved unadjudicated!
    def _agy_case_b(req: ReviewRequest, _stop: Any) -> ReviewResult:
        if req.review_mode == ReviewMode.SKEPTIC_VERIFY:
            return ReviewResult(
                summary="refuted",
                findings=[],
                verdicts=[
                    FindingVerificationVerdict(
                        finding_id=req.prior_findings[0].id,
                        confirmed=False,
                        rationale="False positive.",
                    )
                ],
            )
        return ReviewResult(summary="a seat", findings=[f_from_agy])

    def _codex_case_b(req: ReviewRequest, _stop: Any) -> ReviewResult:
        if req.review_mode == ReviewMode.SKEPTIC_VERIFY:
            raise RunnerTimeoutError("judge timed out", timeout_sec=60, elapsed_ms=60_000)
        return ReviewResult(summary="c seat", findings=[f_from_codex])

    c_b = _ScriptedRunner(runner_kind="codex", model="gpt-6.3-astra", on_review=_codex_case_b)
    a_b = _ScriptedRunner(runner_kind="antigravity", model="Gemini Neon", on_review=_agy_case_b)
    sem = threading.Semaphore(1)
    orch_b = ReviewOrchestrator(
        sandbox=sandbox,
        runner=c_b,
        policy=ReviewPolicyConfig(skeptic_verifier_mode="auto"),
        agent_call_semaphore=sem,
    )
    res_b = orch_b.execute_review(
        run_id="run-iso-b",
        spec=spec,
        worktree_path=repo,
        base_sha=base_sha,
        head_sha=head_sha,
        round_num=0,
        diff_text=diff_text,
        changed_files=["app/core.py", "app/helper.py"],
        stage="converge",
        council_plan=plan,
        council_member_targets=(
            BoundCouncilTarget("configured", 0, m_codex, c_b, "/bin/codex"),
            BoundCouncilTarget("configured", 1, m_agy, a_b, "/bin/agy"),
        ),
    )
    by_title_b = {f.title: f for f in res_b.findings}
    assert by_title_b["Codex blocker"].disposition == FindingDisposition.REFUTED_BY_VERIFIER
    assert by_title_b["Agy major"].disposition == FindingDisposition.ACTIVE
    assert by_title_b["Agy major"].severity == FindingSeverity.MAJOR
    assert res_b.skeptic_summary is not None
    assert res_b.skeptic_summary.refuted_count == 1
    assert res_b.skeptic_summary.unadjudicated_count == 1
    assert res_b.skeptic_summary.completed is False
    # Semaphore released cleanly after timeout
    assert sem.acquire(blocking=False) is True
    sem.release()


def test_judge_worktree_mutation_and_cancellation_propagate_even_on_exception(
    tmp_path: Path,
) -> None:
    """ReadOnlyReviewViolationError and stop_event cancellation always propagate on batch error."""
    repo = _init_repo(tmp_path)
    sandbox, base_sha, head_sha, diff_text = _prepare_commit(repo)
    spec = SpecContract(
        id="FEAT-604",
        slug="integrity-cancel",
        title="Integrity and cancellation",
        kind=SpecKind.FEAT,
        status=SpecStatus.READY,
        target_branch="main",
        allowed_paths=["app/"],
    )
    m_codex = ResolvedCouncilMember("codex", "gpt-6.3-astra", None, "configured")
    m_agy = ResolvedCouncilMember("antigravity", "Gemini Neon", None, "configured")
    plan = CouncilExecutionPlan(
        trigger=CouncilTriggerReason.PROTECTED_BRANCH,
        effective_mode="blocking",
        seats=1,
        max_parallel_seats=1,
        members=(m_codex, m_agy),
    )

    def _seat_bug(_req: ReviewRequest, _stop: Any) -> ReviewResult:
        return ReviewResult(summary="bug", findings=[_mk_finding("f1", file_path="app/core.py")])

    # 1. Mutation + exception -> ReadOnlyReviewViolationError MUST propagate!
    def _mutating_judge(req: ReviewRequest, _stop: Any) -> ReviewResult:
        (req.worktree_path / "dirty_judge.txt").write_text("tampered\n", encoding="utf-8")
        raise RuntimeError("ordinary error after mutation")

    c1 = _ScriptedRunner(runner_kind="codex", model="gpt-6.3-astra", on_review=_seat_bug)
    a1 = _ScriptedRunner(runner_kind="antigravity", model="Gemini Neon", on_review=_mutating_judge)
    orch1 = ReviewOrchestrator(
        sandbox=sandbox,
        runner=c1,
        policy=ReviewPolicyConfig(skeptic_verifier_mode="auto"),
    )
    with pytest.raises(ReadOnlyReviewViolationError, match="mutated read-only worktree"):
        orch1.execute_review(
            run_id="run-mut",
            spec=spec,
            worktree_path=repo,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/core.py"],
            stage="converge",
            council_plan=plan,
            council_member_targets=(
                BoundCouncilTarget("configured", 0, m_codex, c1, "/bin/codex"),
                BoundCouncilTarget("configured", 1, m_agy, a1, "/bin/agy"),
            ),
        )
    (repo / "dirty_judge.txt").unlink()

    # 2. stop_event set during exception -> cancellation RuntimeError MUST propagate!
    stop_ev = threading.Event()

    def _cancelling_judge(_req: ReviewRequest, _stop: Any) -> ReviewResult:
        stop_ev.set()
        raise RuntimeError("interrupted")

    a2 = _ScriptedRunner(
        runner_kind="antigravity", model="Gemini Neon", on_review=_cancelling_judge
    )
    orch2 = ReviewOrchestrator(
        sandbox=sandbox,
        runner=c1,
        policy=ReviewPolicyConfig(skeptic_verifier_mode="auto"),
    )
    with pytest.raises(RuntimeError, match="cancelled"):
        orch2.execute_review(
            run_id="run-cancel",
            spec=spec,
            worktree_path=repo,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/core.py"],
            stage="converge",
            council_plan=plan,
            council_member_targets=(
                BoundCouncilTarget("configured", 0, m_codex, c1, "/bin/codex"),
                BoundCouncilTarget("configured", 1, m_agy, a2, "/bin/agy"),
            ),
            stop_event=stop_ev,
        )


# ======================================================================
# 3. Authorized Round-1+ Frozen-Delta Council Convergence & Fallbacks
# ======================================================================


def test_round0_council_round1_frozen_delta_with_heterogeneous_judge_and_retained_ledger_protection(
    tmp_path: Path,
) -> None:
    """Round 0 Council -> Round 1 split delta + peer Judge on new delta finding."""
    repo = _init_repo(tmp_path)
    primary_calls: list[ReviewRequest] = []
    agy_calls: list[ReviewRequest] = []
    codex_calls: list[ReviewRequest] = []
    posted_comments: list[str] = []

    def _primary_review(req: ReviewRequest, _stop: Any) -> ReviewResult:
        primary_calls.append(req)
        if req.review_mode == ReviewMode.LEDGER_AUDIT:
            # Round 1: leave prior ledger item UNRESOLVED so we verify Judge cannot override it;
            # Round 2: resolve it with pinned head anchor!
            if req.round_num == 1:
                return ReviewResult(
                    summary="still open",
                    findings=[],
                    ledger_resolutions=[
                        LedgerResolutionVerdict(
                            finding_id=item.id,
                            status="unresolved",
                            rationale="Still broken on round 1.",
                            still_blocking_detail="Still broken.",
                        )
                        for item in req.prior_findings
                    ],
                )
            return ReviewResult(
                summary="resolved on round 2",
                findings=[],
                ledger_resolutions=[
                    LedgerResolutionVerdict(
                        finding_id=item.id,
                        status="resolved",
                        rationale="Fixed in round 2.",
                        anchors=[
                            CodeAnchor(
                                side="head",
                                file_path="app/change_r2.py",
                                start_line=1,
                                end_line=1,
                                quote="ROUND = 2",
                            )
                        ],
                    )
                    for item in req.prior_findings
                ],
            )
        if req.review_mode == ReviewMode.DELTA_ATTACK and req.round_num == 1:
            return ReviewResult(
                summary="new delta candidate",
                findings=[
                    _mk_finding(
                        "delta-fp",
                        run_id=req.run_id,
                        round_num=1,
                        severity=FindingSeverity.MAJOR,
                        file_path="app/change_r1.py",
                        line=1,
                        title="Speculative delta nit",
                        detail="Speculative.",
                        evidence_trace="app/change_r1.py:1 -> speculative",
                    )
                ],
            )
        return ReviewResult(summary="delta clean", findings=[])

    def _agy_seat_and_judge(req: ReviewRequest, _stop: Any) -> ReviewResult:
        agy_calls.append(req)
        if req.review_mode == ReviewMode.SKEPTIC_VERIFY:
            # Round 0: confirm Codex's blocker; Round 1: refute DELTA_ATTACK's speculative nit
            # AND attempt to refute a retained ledger ID (must be ignored by batch isolation!)
            verdicts = [
                FindingVerificationVerdict(
                    finding_id=f.id,
                    confirmed=(req.round_num == 0),
                    rationale="Confirmed r0" if req.round_num == 0 else "Refuted speculative r1",
                )
                for f in req.prior_findings
            ]
            if req.round_num == 1:
                verdicts.append(
                    FindingVerificationVerdict(
                        finding_id=f"{req.run_id}-converge-r1-f2",
                        confirmed=False,
                        rationale="Illegal attempt to refute retained ledger item!",
                    )
                )
            return ReviewResult(summary="agy judged", findings=[], verdicts=verdicts)
        return ReviewResult(summary="agy seat clean", findings=[])

    def _codex_seat(req: ReviewRequest, _stop: Any) -> ReviewResult:
        codex_calls.append(req)
        if req.round_num == 0 and req.review_mode == ReviewMode.FULL:
            return ReviewResult(
                summary="r0 blocker",
                findings=[
                    _mk_finding(
                        "c-r0",
                        run_id=req.run_id,
                        round_num=0,
                        severity=FindingSeverity.MAJOR,
                        file_path="app/change_r0.py",
                        line=1,
                        title="Round 0 real bug",
                        detail="Real defect.",
                        evidence_trace="app/change_r0.py:1 -> bug",
                    )
                ],
            )
        return ReviewResult(summary="codex clean", findings=[])

    primary_codex = _ScriptedRunner(
        runner_kind="codex",
        model="gpt-6.3-astra",
        effort=ReasoningEffort.MEDIUM,
        on_review=_primary_review,
    )
    agy_member = _ScriptedRunner(
        runner_kind="antigravity",
        model="Gemini Neon",
        effort=ReasoningEffort.HIGH,
        on_review=_agy_seat_and_judge,
    )
    codex_member = _ScriptedRunner(
        runner_kind="codex",
        model="gpt-6.3-astra",
        effort=ReasoningEffort.MEDIUM,
        on_review=_codex_seat,
    )

    cfg = ProjectConfig(
        host=HostKind.LOCAL,
        default_verify_cmd="true",
        protected_branches=["main"],
        max_autofix_rounds=2,
        review_model="gpt-6.3-astra",
        review_policy=ReviewPolicyConfig(
            scope_policy=ReviewScopePolicy.FROZEN_DELTA,
            enforce_monotonic_convergence=False,
            skeptic_verifier_mode="auto",
            council=CouncilPolicyConfig(
                mode="blocking",
                seats=2,
                members=[
                    CouncilMemberConfig(
                        runner=RunnerKind.ANTIGRAVITY,
                        model="Gemini Neon",
                        effort=ReasoningEffort.HIGH,
                    ),
                    CouncilMemberConfig(
                        runner=RunnerKind.CODEX,
                        model="gpt-6.3-astra",
                        effort=ReasoningEffort.MEDIUM,
                    ),
                ],
            ),
        ),
    )

    class _CommentHost(LocalGitAdapter):
        def post_comment(self, *, pr_number: int, body: str) -> None:
            posted_comments.append(body)
            super().post_comment(pr_number=pr_number, body=body)

    store = RuntimeStore(repo / ".forgecruise" / "state" / "rt.db")
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    sandbox = GitWorktreeSandbox(
        repo,
        protected_paths=cfg.protected_paths,
        worktrees_root=repo / ".forgecruise" / "state" / "worktrees",
        state_dir=repo / ".forgecruise" / "state",
    )
    host = _CommentHost(repo, store)
    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=primary_codex,
        review_runner=primary_codex,
        council_member_runners=[agy_member, codex_member],
        host=host,
    )
    spec = _ready_spec(spec_store, spec_id="FEAT-605", target_branch="main")
    run = engine.execute_spec(spec)
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL

    # Round 0: 2 Council FULL seats (1 agy + 1 codex) + 1 agy Judge call.
    # Round 1: LEDGER_AUDIT (retained) + DELTA_ATTACK (1 speculative nit) -> refuted by agy!
    # Retained ledger item was NOT overridden by agy Judge -> proceeded to Round 2!
    # Round 2: LEDGER_AUDIT (resolved) + DELTA_ATTACK (clean) -> PASSED!
    assert [r.review_mode for r in primary_calls] == [
        ReviewMode.LEDGER_AUDIT,
        ReviewMode.DELTA_ATTACK,
        ReviewMode.LEDGER_AUDIT,
        ReviewMode.DELTA_ATTACK,
    ]
    assert [r.review_mode for r in agy_calls] == [
        ReviewMode.FULL,
        ReviewMode.SKEPTIC_VERIFY,
        ReviewMode.SKEPTIC_VERIFY,
    ]
    assert [r.review_mode for r in codex_calls] == [ReviewMode.FULL]

    # Exactly 1 real Council event (Round 0) + 2 Frozen-Delta events (Rounds 1, 2)
    evs = _run_events(store, run.id)
    assert [ev.payload["round"] for ev in evs if ev.event_type == "review.council_completed"] == [0]
    assert [
        ev.payload["round"] for ev in evs if ev.event_type == "review.frozen_delta_completed"
    ] == [1, 2]

    # Honest PR comments: Round 0 full_council, Rounds 1-2 frozen_delta with zero synthetic seats!
    assert len(posted_comments) == 3
    assert "`full_council`" in posted_comments[0]
    assert "### Council Judge" in posted_comments[0]
    for delta_comment in posted_comments[1:]:
        assert "`frozen_delta`" in delta_comment
        assert "ForgeCruise Council Review" not in delta_comment
        assert "| Seat |" not in delta_comment
    assert "Refuted speculative r1" in posted_comments[1]


def test_missing_or_mismatched_history_falls_back_to_full_council_and_empty_ledger_skips_audit(
    tmp_path: Path,
) -> None:
    """Missing/mismatched history falls back to full Council; known empty ledger skips audit."""
    repo = _init_repo(tmp_path)
    seat_calls: list[ReviewRequest] = []
    primary_calls: list[ReviewRequest] = []

    def _primary_fn(req: ReviewRequest, _stop: Any) -> ReviewResult:
        primary_calls.append(req)
        return ReviewResult(summary="primary ok", findings=[])

    def _seat_fn(req: ReviewRequest, _stop: Any) -> ReviewResult:
        seat_calls.append(req)
        return ReviewResult(summary="seat ok", findings=[])

    primary = _ScriptedRunner(runner_kind="codex", model="gpt-6.3-astra", on_review=_primary_fn)
    seat_a = _ScriptedRunner(runner_kind="antigravity", model="Gemini Neon", on_review=_seat_fn)
    seat_b = _ScriptedRunner(runner_kind="codex", model="gpt-6.3-astra", on_review=_seat_fn)

    cfg = ProjectConfig(
        host=HostKind.LOCAL,
        default_verify_cmd="true",
        protected_branches=["main"],
        review_policy=ReviewPolicyConfig(
            scope_policy=ReviewScopePolicy.FROZEN_DELTA,
            skeptic_verifier_mode="off",
            council=CouncilPolicyConfig(
                mode="blocking",
                seats=2,
                members=[
                    CouncilMemberConfig(runner=RunnerKind.ANTIGRAVITY, model="Gemini Neon"),
                    CouncilMemberConfig(runner=RunnerKind.CODEX, model="gpt-6.3-astra"),
                ],
            ),
        ),
    )
    store = RuntimeStore(repo / ".forgecruise" / "state" / "hist.db")
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    sandbox = GitWorktreeSandbox(
        repo,
        protected_paths=cfg.protected_paths,
        worktrees_root=repo / ".forgecruise" / "state" / "worktrees",
        state_dir=repo / ".forgecruise" / "state",
    )
    host = LocalGitAdapter(repo, store)
    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=primary,
        review_runner=primary,
        council_member_runners=[seat_a, seat_b],
        host=host,
    )
    spec = _ready_spec(spec_store, spec_id="FEAT-606", target_branch="main")
    wt, base_sha = sandbox.prepare_worktree(spec.id, "fc/FEAT-606-hist", "main")
    (wt / "app" / "core.py").write_text("VALUE = 10\n", encoding="utf-8")
    h0 = sandbox.commit_all(wt, "r0")
    (wt / "app" / "core.py").write_text("VALUE = 20\n", encoding="utf-8")
    h1 = sandbox.commit_all(wt, "r1")
    diff_h1 = sandbox.get_diff(wt, base_sha)

    run = store.create_run(
        RunRecord(
            id="run-hist",
            spec_id=spec.id,
            phase=RunPhase.IN_REVIEW,
            stage=RunStage.CONVERGE,
            branch_name="fc/FEAT-606-hist",
            target_branch="main",
            base_sha=base_sha,
            head_sha=h1,
        )
    )

    # 1. No prior completed Council event -> Round 1 with arbitrary prev_head_sha falls back to FULL
    run_convergent_review(
        engine.runtime,
        run_id=run.id,
        spec=spec,
        worktree_path=wt,
        base_sha=base_sha,
        head_sha=h1,
        round_num=1,
        diff_text=diff_h1,
        changed_files=["app/core.py"],
        stage="converge",
        prev_head_sha=h0,
        prior_findings=[],
        runner=primary,
    )
    assert len(seat_calls) == 2
    assert len(primary_calls) == 0

    # 2. Seed completed Round 0 Council at h0 with 0 blockers (known empty ledger)
    #    -> Round 1 with prev_head_sha=h0, prior_findings=None still falls back to FULL!
    seat_calls.clear()
    primary_calls.clear()
    plan = engine.runtime.resolve_council_plan(spec, stage="converge", review_runner=primary)
    store.append_event(
        "review.council_completed",
        "r0 clean",
        spec_id=spec.id,
        run_id=run.id,
        payload={
            "round": 0,
            "stage": "converge",
            "mode": "blocking",
            "verdict": CouncilVerdict.READY_TO_MERGE.value,
            "base_sha": base_sha,
            "head_sha": h0,
            "blocking_findings": 0,
            "plan_digest": plan.plan_digest(),
        },
    )
    run_convergent_review(
        engine.runtime,
        run_id=run.id,
        spec=spec,
        worktree_path=wt,
        base_sha=base_sha,
        head_sha=h1,
        round_num=1,
        diff_text=diff_h1,
        changed_files=["app/core.py"],
        stage="converge",
        prev_head_sha=h0,
        prior_findings=None,
        runner=primary,
    )
    assert len(seat_calls) == 2
    assert len(primary_calls) == 0

    # 3. Known empty ledger (`prior_findings=[]`) matching completed r0 Council at h0:
    #    skips LEDGER_AUDIT and runs isolated DELTA_ATTACK only!
    seat_calls.clear()
    primary_calls.clear()
    run_convergent_review(
        engine.runtime,
        run_id=run.id,
        spec=spec,
        worktree_path=wt,
        base_sha=base_sha,
        head_sha=h1,
        round_num=1,
        diff_text=diff_h1,
        changed_files=["app/core.py"],
        stage="converge",
        prev_head_sha=h0,
        prior_findings=[],
        runner=primary,
    )
    assert len(seat_calls) == 0
    assert [r.review_mode for r in primary_calls] == [ReviewMode.DELTA_ATTACK]

    # 4. Explicit ReviewMode.FULL always runs full Council even with verified history!
    seat_calls.clear()
    primary_calls.clear()
    run_convergent_review(
        engine.runtime,
        run_id=run.id,
        spec=spec,
        worktree_path=wt,
        base_sha=base_sha,
        head_sha=h1,
        round_num=1,
        diff_text=diff_h1,
        changed_files=["app/core.py"],
        stage="converge",
        prev_head_sha=h0,
        prior_findings=[],
        runner=primary,
        review_mode=ReviewMode.FULL,
    )
    assert len(seat_calls) == 2
    assert len(primary_calls) == 0


def test_clean_promotion_frozen_delta_and_incomplete_precedence(tmp_path: Path) -> None:
    """Promotion Spec runs Round 0 Council -> Round 1 FROZEN_DELTA cleanly; INCOMPLETE wins."""
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-b", "feat/promo-607", "main")
    (repo / "app" / "promo.py").write_text("PROMO = 1\n", encoding="utf-8")
    _git(repo, "add", "app/promo.py")
    _git(repo, "commit", "-m", "feat: promo")
    _git(repo, "checkout", "main")

    primary_calls: list[ReviewRequest] = []
    seat_calls: list[ReviewRequest] = []

    def _primary_fn(req: ReviewRequest, _stop: Any) -> ReviewResult:
        primary_calls.append(req)
        if req.review_mode == ReviewMode.LEDGER_AUDIT:
            return ReviewResult(
                summary="resolved",
                findings=[],
                ledger_resolutions=[
                    LedgerResolutionVerdict(
                        finding_id=item.id,
                        status="resolved",
                        rationale="Fixed in promotion round 1.",
                        anchors=[
                            CodeAnchor(
                                side="head",
                                file_path="app/change_r1.py",
                                start_line=1,
                                end_line=1,
                                quote="ROUND = 1",
                            )
                        ],
                    )
                    for item in req.prior_findings
                ],
            )
        return ReviewResult(summary="delta clean", findings=[])

    def _seat_a_fn(req: ReviewRequest, _stop: Any) -> ReviewResult:
        seat_calls.append(req)
        if req.round_num == 0:
            return ReviewResult(
                summary="r0 promo blocker",
                findings=[
                    _mk_finding(
                        "p0",
                        run_id=req.run_id,
                        round_num=0,
                        severity=FindingSeverity.MAJOR,
                        file_path="app/promo.py",
                        line=1,
                        title="Promo r0 blocker",
                    )
                ],
            )
        return ReviewResult(summary="clean", findings=[])

    def _seat_b_fn(req: ReviewRequest, _stop: Any) -> ReviewResult:
        seat_calls.append(req)
        return ReviewResult(summary="clean", findings=[])

    primary = _ScriptedRunner(runner_kind="codex", model="gpt-6.3-astra", on_review=_primary_fn)
    seat_a = _ScriptedRunner(runner_kind="antigravity", model="Gemini Neon", on_review=_seat_a_fn)
    seat_b = _ScriptedRunner(runner_kind="codex", model="gpt-6.3-astra", on_review=_seat_b_fn)

    cfg = ProjectConfig(
        host=HostKind.LOCAL,
        default_verify_cmd="true",
        protected_branches=["main"],
        promotion_autofix=True,
        review_policy=ReviewPolicyConfig(
            scope_policy=ReviewScopePolicy.FROZEN_DELTA,
            skeptic_verifier_mode="off",
            promotion_final_audit=True,
            council=CouncilPolicyConfig(
                mode="blocking",
                seats=2,
                members=[
                    CouncilMemberConfig(runner=RunnerKind.ANTIGRAVITY, model="Gemini Neon"),
                    CouncilMemberConfig(runner=RunnerKind.CODEX, model="gpt-6.3-astra"),
                ],
            ),
        ),
    )
    store = RuntimeStore(repo / ".forgecruise" / "state" / "promo.db")
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    sandbox = GitWorktreeSandbox(
        repo,
        protected_paths=cfg.protected_paths,
        worktrees_root=repo / ".forgecruise" / "state" / "worktrees",
        state_dir=repo / ".forgecruise" / "state",
    )
    host = LocalGitAdapter(repo, store)
    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=primary,
        review_runner=primary,
        council_member_runners=[seat_a, seat_b],
        host=host,
    )
    promo = spec_store.create_promotion_spec(
        promote_from="feat/promo-607",
        target_branch="main",
        spec_id="PROMOTE-607",
        wait_for_branch_specs=False,
    )
    promo = spec_store.save_spec(promo.model_copy(update={"status": SpecStatus.READY}))
    run = engine.execute_promotion(promo)
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    # Round 0: 2 Council FULL seats; Round 1: LEDGER_AUDIT + DELTA_ATTACK; 0 FINAL_BLOCKER_AUDIT!
    assert len(seat_calls) == 2
    assert [r.review_mode for r in primary_calls] == [
        ReviewMode.LEDGER_AUDIT,
        ReviewMode.DELTA_ATTACK,
    ]
    assert not any(r.review_mode == ReviewMode.FINAL_BLOCKER_AUDIT for r in primary_calls)

    # INCOMPLETE takes strict precedence over clean or downgraded findings
    assert compute_engine_council_verdict(complete=False, findings=[]) == CouncilVerdict.INCOMPLETE
    assert (
        compute_engine_council_verdict(
            complete=True,
            findings=[_mk_finding("min1", severity=FindingSeverity.MINOR)],
        )
        == CouncilVerdict.READY_TO_MERGE
    )
    # Backward compatibility of SkepticExecutionSummary serialization
    legacy_payload = {
        "mode": "auto",
        "invoked": True,
        "completed": True,
        "candidate_count": 1,
        "confirmed_count": 1,
        "refuted_count": 0,
    }
    parsed = SkepticExecutionSummary.model_validate(legacy_payload)
    assert parsed.batches == []
    assert parsed.unadjudicated_count == 0


# ======================================================================
# 4. Rubric & Charter Calibration + apply_ledger_audit_resolutions Checks
# ======================================================================


def test_rubric_and_seat_catalog_threat_model_calibration(tmp_path: Path) -> None:
    """SEAT_CATALOG and SKEPTIC_VERIFY prompt enforce concrete triggers and 4 presumptions."""
    by_id = {seat.seat_id: seat for seat in SEAT_CATALOG}
    sec_focus = by_id["security_invariants"].focus
    test_focus = by_id["tests_regression"].focus

    assert "TOCTOU" in sec_focus
    assert "tracked escaping symlink" in sec_focus
    assert "Markdown/prompt injection" in sec_focus
    assert "git reset --hard" in sec_focus
    assert "rebuttable non-blocking" in sec_focus
    assert "recursive defensive layering" in test_focus
    assert "add a test" in test_focus
    assert "explicit Spec requirements" in test_focus

    spec = SpecContract(
        id="FEAT-608",
        slug="prompt-check",
        title="Prompt calibration",
        kind=SpecKind.FEAT,
        status=SpecStatus.READY,
        target_branch="main",
        body_markdown="## Goal\nVerify prompt rubric.",
    )
    req = ReviewRequest(
        run_id="run-prompt",
        spec=spec,
        worktree_path=tmp_path,
        base_sha="a" * 40,
        head_sha="b" * 40,
        round_num=0,
        review_mode=ReviewMode.SKEPTIC_VERIFY,
        prior_findings=[_mk_finding("f-prompt")],
    )
    prompt = build_review_prompt(req)
    assert "concrete, reachable trigger and real consequence" in prompt
    assert "TOCTOU" in prompt
    assert "tracked escaping symlink" in prompt
    assert "Markdown/prompt injection" in prompt
    assert "git reset --hard" in prompt
    assert "Recursive defensive layering" in prompt
    assert 'pure "add a test"' in prompt
    assert "Missing reviewer context is NEVER grounds for refutation" in prompt
    assert "Preserve explicit Spec Contract requirements" in prompt


def test_apply_ledger_audit_resolutions_head_prev_deletion_and_fail_closed(tmp_path: Path) -> None:
    """Verify head anchor, prev deletion anchor, and fail-closed rejection on protocol errors."""
    repo = _init_repo(tmp_path)
    sandbox = GitWorktreeSandbox(
        repo,
        protected_paths=[],
        worktrees_root=repo / ".forgecruise" / "state" / "worktrees",
        state_dir=repo / ".forgecruise" / "state",
    )
    (repo / "app" / "mod.py").write_text("BUGGY = True\nKEEP = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "prev")
    prev_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "app" / "mod.py").write_text("KEEP = 1\nFIXED = True\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "head")
    head_sha = _git(repo, "rev-parse", "HEAD")
    delta_diff, _ = sandbox.get_diff_between(repo, prev_sha, head_sha)

    f_head = _mk_finding("f-head", file_path="app/mod.py", line=2, title="Needs FIXED")
    f_del = _mk_finding("f-del", file_path="app/mod.py", line=1, title="Remove BUGGY")

    # 1. Head anchor + prev deletion anchor both verify and close cleanly
    retained, _notes, err = apply_ledger_audit_resolutions(
        [f_head, f_del],
        [
            LedgerResolutionVerdict(
                finding_id="f-head",
                status="resolved",
                rationale="Added FIXED = True.",
                anchors=[
                    CodeAnchor(
                        side="head",
                        file_path="app/mod.py",
                        start_line=2,
                        end_line=2,
                        quote="FIXED = True",
                    )
                ],
            ),
            LedgerResolutionVerdict(
                finding_id="f-del",
                status="resolved",
                rationale="Deleted BUGGY = True.",
                anchors=[
                    CodeAnchor(
                        side="prev",
                        file_path="app/mod.py",
                        start_line=1,
                        end_line=1,
                        quote="BUGGY = True",
                    )
                ],
            ),
        ],
        sandbox=sandbox,
        worktree_path=repo,
        head_sha=head_sha,
        prev_head_sha=prev_sha,
        delta_diff_text=delta_diff,
        round_num=1,
    )
    assert err is None
    assert retained == []

    # 2. Prev anchor citing an UNCHANGED line fails closed and retains the finding!
    retained_unch, _notes, err_unch = apply_ledger_audit_resolutions(
        [f_del],
        [
            LedgerResolutionVerdict(
                finding_id="f-del",
                status="resolved",
                rationale="Claimed KEEP was deleted.",
                anchors=[
                    CodeAnchor(
                        side="prev",
                        file_path="app/mod.py",
                        start_line=2,
                        end_line=2,
                        quote="KEEP = 1",
                    )
                ],
            )
        ],
        sandbox=sandbox,
        worktree_path=repo,
        head_sha=head_sha,
        prev_head_sha=prev_sha,
        delta_diff_text=delta_diff,
        round_num=1,
    )
    assert err_unch is None
    assert len(retained_unch) == 1
    assert "not deleted or modified" in retained_unch[0].disposition_reason

    # 3. Duplicate ID / unknown ID fail closed with protocol_error preserving ALL open blockers!
    retained_dup, _notes, err_dup = apply_ledger_audit_resolutions(
        [f_head, f_del],
        [
            LedgerResolutionVerdict(finding_id="f-head", status="unresolved", rationale="a"),
            LedgerResolutionVerdict(finding_id="f-head", status="resolved", rationale="b"),
        ],
        sandbox=sandbox,
        worktree_path=repo,
        head_sha=head_sha,
        prev_head_sha=prev_sha,
        delta_diff_text=delta_diff,
        round_num=1,
    )
    assert err_dup is not None and "duplicate" in err_dup.lower()
    assert len(retained_dup) == 2

    retained_unk, _notes, err_unk = apply_ledger_audit_resolutions(
        [f_head],
        [LedgerResolutionVerdict(finding_id="unknown-id", status="resolved", rationale="x")],
        sandbox=sandbox,
        worktree_path=repo,
        head_sha=head_sha,
        prev_head_sha=prev_sha,
        delta_diff_text=delta_diff,
        round_num=1,
    )
    assert err_unk is not None and "unknown" in err_unk.lower()
    assert len(retained_unk) == 1

    # 4. Council comment formatting includes full_council, refs, and Judge summary cleanly
    m_agy = ResolvedCouncilMember("antigravity", "Gemini Neon", None, "configured")
    plan = CouncilExecutionPlan(
        trigger=CouncilTriggerReason.PROTECTED_BRANCH,
        effective_mode="blocking",
        seats=1,
        max_parallel_seats=1,
        members=(m_agy,),
    )
    c_res = CouncilExecutionResult(
        plan=plan,
        seat_results=(
            CouncilSeatResult(
                seat_index=1,
                charter=SEAT_CATALOG[0],
                runner_name="antigravity",
                requested_model="Gemini Neon",
                status="ok",
                review_result=ReviewResult(summary="ok", findings=[]),
                executed_runner_name="antigravity",
                executed_model="Gemini Neon",
            ),
        ),
        findings=[],
        merged_result=ReviewResult(summary="ok", findings=[]),
        verdict=CouncilVerdict.READY_TO_MERGE,
        complete=True,
        duration_ms=10,
    )
    comment = format_engine_council_comment(
        c_res,
        head_sha=head_sha,
        round_num=0,
        base_sha=prev_sha,
    )
    assert "`full_council`" in comment
    assert f"`{prev_sha[:12]}..{head_sha[:12]}`" in comment


def test_skeptic_verify_prompt_full_vs_incremental_shell_and_toolless(tmp_path: Path) -> None:
    """Compare full vs incremental SKEPTIC_VERIFY prompts in shell-enabled and tool-less modes."""
    base_sha = "1" * 40
    prev_sha = "2" * 40
    head_sha = "3" * 40
    spec = SpecContract(
        id="FIX-016",
        slug="causal-judge",
        title="Causal Judge calibration",
        kind=SpecKind.FIX,
        status=SpecStatus.READY,
        target_branch="main",
        body_markdown="## Goal\nVerify prev-to-head causal attribution.",
    )
    candidate = _mk_finding(
        "f-inc-1",
        file_path="app/core.py",
        line=12,
        title="Possible null deref in touched file",
        detail="Check whether Round 1 introduced or worsened this path.",
    )
    full_req = ReviewRequest(
        run_id="run-full-judge",
        spec=spec,
        worktree_path=tmp_path,
        base_sha=base_sha,
        prev_head_sha=None,
        head_sha=head_sha,
        round_num=0,
        diff_text="CANDIDATE_AND_CALLER_SLICE",
        delta_diff_text="UNUSED_DELTA_ONLY_MARKER",
        changed_files=["app/core.py", "app/caller.py"],
        review_mode=ReviewMode.SKEPTIC_VERIFY,
        prior_findings=[candidate],
    )
    inc_req = full_req.model_copy(
        update={
            "run_id": "run-inc-judge",
            "round_num": 1,
            "prev_head_sha": prev_sha,
        }
    )

    # 1. Shell-enabled incremental Judge leads with prev_head_sha..head_sha ahead of base..head
    inc_shell = build_review_prompt(inc_req, allow_shell_inspection=True)
    prev_cmd = (
        f"git -c core.hooksPath=/dev/null diff --no-ext-diff --no-textconv --no-renames "
        f"{prev_sha} {head_sha} -- <path>"
    )
    base_cmd = (
        f"git -c core.hooksPath=/dev/null diff --no-ext-diff --no-textconv --no-renames "
        f"{base_sha} {head_sha} -- <path>"
    )
    assert prev_cmd in inc_shell
    assert base_cmd in inc_shell
    assert inc_shell.index(prev_cmd) < inc_shell.index(base_cmd)
    assert f"(or `{prev_sha}:<path>` for previous revision)" in inc_shell
    # Candidate + untouched caller inventory stays intact (use_delta_scope not flipped)
    assert '"app/core.py"' in inc_shell
    assert '"app/caller.py"' in inc_shell
    # 4-part structured rationale & unchanged-in-touched-file calibration
    assert "Structured Rationale Requirement" in inc_shell
    assert "(1) the pinned code premise" in inc_shell
    assert "(2) the reachable trigger" in inc_shell
    assert f"against `prev_head_sha` (`{prev_sha}`) vs `head_sha` (`{head_sha}`)" in inc_shell
    assert "pre-existing unchanged defect in a touched file" in inc_shell
    assert "NEVER auto-dismissing a proven severe security, boundary, or data-loss defect" in (
        inc_shell
    )
    assert "(4) the violated Spec/invariant obligation or concrete user/system harm" in inc_shell
    assert "Refute (`confirmed: false`)" in inc_shell
    assert 'adjusted_severity: "minor"' in inc_shell
    assert "Preserve uncertainty (`confirmed: true`) or set `incomplete_reason`" in inc_shell
    assert "Active Engineering Lessons" not in inc_shell
    assert "materiality_category" not in inc_shell
    assert "precondition_count" not in inc_shell

    dirty_req = inc_req.model_copy(
        update={"include_working_tree": True, "untracked_files": ["app/new.py"]}
    )
    dirty_shell = build_review_prompt(dirty_req, allow_shell_inspection=True)
    working_diff = f"--no-renames {base_sha} -- <path>"
    assert (
        dirty_shell.index(prev_cmd) < dirty_shell.index(base_cmd) < dirty_shell.index(working_diff)
    )
    assert f"show {head_sha}:<path>" in dirty_shell
    assert "git -c core.hooksPath=/dev/null status --short" in dirty_shell
    assert "Read any untracked files" in dirty_shell
    assert '"app/new.py"' in dirty_shell

    # 2. Shell-enabled full Judge (prev_head_sha=None) stays base_sha..head_sha primary
    full_shell = build_review_prompt(full_req, allow_shell_inspection=True)
    assert "Prev Head SHA" not in full_shell
    assert "Incremental Causal Primary" not in full_shell
    assert base_cmd in full_shell
    assert prev_sha not in full_shell
    assert "Structured Rationale Requirement" in full_shell
    assert "Active Engineering Lessons" not in full_shell

    # 3. Tool-less incremental vs full Judge preserves diff_text slice and avoids shell commands
    inc_toolless = build_review_prompt(inc_req, allow_shell_inspection=False)
    assert "git diff " not in inc_toolless
    assert f"Incremental Causal Priority (`{prev_sha}..{head_sha}`)" in inc_toolless
    assert "CANDIDATE_AND_CALLER_SLICE" in inc_toolless
    assert "UNUSED_DELTA_ONLY_MARKER" not in inc_toolless
    assert "pre-existing unchanged defect in a touched file" in inc_toolless

    full_toolless = build_review_prompt(full_req, allow_shell_inspection=False)
    assert "git diff " not in full_toolless
    assert "Incremental Causal Priority" not in full_toolless
    assert "## Candidate File Unified Diff" in full_toolless
    assert "CANDIDATE_AND_CALLER_SLICE" in full_toolless


def test_incremental_judge_deleted_guard_dual_anchor_boundary_harm_and_missing_context(
    tmp_path: Path,
) -> None:
    """Verify deleted-guard, dual-anchor caller, retained ledger, boundary harm, missing context."""
    repo = _init_repo(tmp_path)
    sandbox = GitWorktreeSandbox(
        repo,
        protected_paths=[],
        worktrees_root=repo / ".forgecruise" / "state" / "worktrees",
        state_dir=repo / ".forgecruise" / "state",
    )
    (repo / "app" / "guard.py").write_text(
        "def check_path(path: str) -> str:\n"
        "    if path.startswith('..'):\n"
        "        raise PermissionError('escape')\n"
        "    return path\n",
        encoding="utf-8",
    )
    (repo / "app" / "caller.py").write_text(
        "from app.guard import check_path\n\n"
        "def run_caller(raw: str) -> int:\n"
        "    return len(check_path(raw))\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base with guard and caller")
    base_sha = _git(repo, "rev-parse", "HEAD")

    # Round 0 commit introduces a ledger bug in app/r0_bug.py and adds a stricter check in guard.py
    (repo / "app" / "r0_bug.py").write_text("BROKEN_R0 = True\n", encoding="utf-8")
    (repo / "app" / "guard.py").write_text(
        "def check_path(path: str) -> str | None:\n"
        "    if path.startswith('..'):\n"
        "        raise PermissionError('escape')\n"
        "    if not path:\n"
        "        raise ValueError('empty')\n"
        "    return path\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "round 0")
    sha_r0 = _git(repo, "rev-parse", "HEAD")

    # Round 1 commit deletes the boundary guard AND returns None on empty path (breaks caller.py!)
    (repo / "app" / "guard.py").write_text(
        "def check_path(path: str) -> str | None:\n"
        "    if not path:\n"
        "        return None\n"
        "    return path\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "round 1 removes boundary guard and breaks caller")
    sha_r1 = _git(repo, "rev-parse", "HEAD")
    full_diff_r1 = sandbox.get_diff(repo, base_sha)

    spec = SpecContract(
        id="FIX-616",
        slug="delta-causal-e2e",
        title="Delta causal end-to-end",
        kind=SpecKind.FIX,
        status=SpecStatus.READY,
        target_branch="main",
        allowed_paths=["app/"],
        body_markdown="## Goal\nKeep path boundary guard intact and preserve caller invariants.",
    )
    prior_ledger_item = _mk_finding(
        "run-e2e-r0-f1",
        run_id="run-e2e",
        round_num=0,
        severity=FindingSeverity.BLOCKER,
        file_path="app/r0_bug.py",
        line=1,
        title="PRIOR_LEDGER_SECRET_BUG",
        detail="Must remain unresolved and bypass Judge re-adjudication.",
    )

    attack_requests: list[ReviewRequest] = []
    judge_requests: list[ReviewRequest] = []

    def _primary_codex(req: ReviewRequest, _stop: Any) -> ReviewResult:
        if req.review_mode == ReviewMode.LEDGER_AUDIT:
            return ReviewResult(
                summary="r0 item still unresolved",
                findings=[],
                ledger_resolutions=[
                    LedgerResolutionVerdict(
                        finding_id=item.id,
                        status="unresolved",
                        rationale="app/r0_bug.py still defines BROKEN_R0 = True.",
                        still_blocking_detail="Still broken.",
                    )
                    for item in req.prior_findings
                ],
            )
        if req.review_mode == ReviewMode.DELTA_ATTACK:
            attack_requests.append(req)
            return ReviewResult(
                summary="Found deleted boundary guard and untouched caller crash",
                findings=[
                    ReviewFinding(
                        id="f-del-guard",
                        run_id=req.run_id,
                        round_num=1,
                        severity=FindingSeverity.BLOCKER,
                        category="boundary",
                        file_path="app/guard.py",
                        line=1,
                        title="Deleted path traversal boundary guard",
                        detail=(
                            "Round 1 deleted the '..' traversal guard in app/guard.py, "
                            "allowing path-boundary escapes."
                        ),
                        evidence_trace=(
                            "prev app/guard.py:2-3 deleted -> check_path('../secret') returns "
                            "unvalidated traversal path"
                        ),
                        changed_anchor=CodeAnchor(
                            side="prev",
                            file_path="app/guard.py",
                            start_line=2,
                            end_line=3,
                            quote=(
                                "    if path.startswith('..'):\n"
                                "        raise PermissionError('escape')"
                            ),
                        ),
                    ),
                    ReviewFinding(
                        id="f-caller-crash",
                        run_id=req.run_id,
                        round_num=1,
                        severity=FindingSeverity.MAJOR,
                        category="correctness",
                        file_path="app/caller.py",
                        line=4,
                        title="Untouched caller crashes with TypeError on None",
                        detail="Round 1 changed check_path('') to return None, crashing len().",
                        evidence_trace=(
                            "app/guard.py:3 returns None -> app/caller.py:4 len(None) -> TypeError"
                        ),
                        changed_anchor=CodeAnchor(
                            side="head",
                            file_path="app/guard.py",
                            start_line=2,
                            end_line=3,
                            quote="    if not path:\n        return None",
                        ),
                        impact_anchor=CodeAnchor(
                            side="head",
                            file_path="app/caller.py",
                            start_line=3,
                            end_line=4,
                            quote=(
                                "def run_caller(raw: str) -> int:\n    return len(check_path(raw))"
                            ),
                        ),
                    ),
                ],
            )
        return ReviewResult(summary="clean", findings=[])

    def _agy_judge(req: ReviewRequest, _stop: Any) -> ReviewResult:
        if req.review_mode == ReviewMode.SKEPTIC_VERIFY:
            judge_requests.append(req)
            return ReviewResult(
                summary="Confirmed deleted boundary guard and caller crash",
                findings=[],
                verdicts=[
                    FindingVerificationVerdict(
                        finding_id=f.id,
                        confirmed=True,
                        rationale=(
                            "Verified against prev_head_sha..head_sha: regression introduced in "
                            "Round 1 with concrete harm."
                        ),
                    )
                    for f in req.prior_findings
                ],
            )
        return ReviewResult(summary="seat clean", findings=[])

    codex_runner = _ScriptedRunner(
        runner_kind="codex", model="gpt-6.3-astra", on_review=_primary_codex
    )
    agy_runner = _ScriptedRunner(
        runner_kind="antigravity", model="Gemini Neon", on_review=_agy_judge
    )
    m_codex = ResolvedCouncilMember("codex", "gpt-6.3-astra", None, "configured")
    m_agy = ResolvedCouncilMember("antigravity", "Gemini Neon", None, "configured")
    plan = CouncilExecutionPlan(
        trigger=CouncilTriggerReason.PROTECTED_BRANCH,
        effective_mode="blocking",
        seats=2,
        max_parallel_seats=2,
        members=(m_agy, m_codex),
    )
    targets = (
        BoundCouncilTarget("configured", 0, m_agy, agy_runner, "/bin/agy"),
        BoundCouncilTarget("configured", 1, m_codex, codex_runner, "/bin/codex"),
    )

    orch = ReviewOrchestrator(
        sandbox=sandbox,
        runner=codex_runner,
        policy=ReviewPolicyConfig(
            scope_policy=ReviewScopePolicy.FROZEN_DELTA,
            skeptic_verifier_mode="auto",
        ),
    )
    res = orch.execute_review(
        run_id="run-e2e",
        spec=spec,
        worktree_path=repo,
        base_sha=base_sha,
        head_sha=sha_r1,
        round_num=1,
        diff_text=full_diff_r1,
        changed_files=["app/r0_bug.py", "app/guard.py"],
        stage="converge",
        prev_head_sha=sha_r0,
        prior_findings=[prior_ledger_item],
        prior_review_verified=True,
        council_plan=plan,
        council_member_targets=targets,
    )

    assert res.passed is False
    # 1. DELTA_ATTACK received zero prior ledger and explicit causal-attribution rubric
    assert len(attack_requests) == 1
    assert attack_requests[0].prior_findings == []
    attack_prompt = build_review_prompt(attack_requests[0])
    assert "PRIOR_LEDGER_SECRET_BUG" not in attack_prompt
    assert "Frozen Issue Ledger" not in attack_prompt
    assert "Explicit Prev-to-Head Causal Attribution" in attack_prompt
    assert "pre-existing unchanged defects" in attack_prompt
    assert "deleted guards/validations" in attack_prompt

    # 2. Incremental Council Judge saw ONLY the 2 new DELTA_ATTACK findings (never retained ledger!)
    assert len(judge_requests) == 1
    j_req = judge_requests[0]
    assert j_req.prev_head_sha == sha_r0
    assert {f.title for f in j_req.prior_findings} == {
        "Deleted path traversal boundary guard",
        "Untouched caller crashes with TypeError on None",
    }
    assert all(f.title != "PRIOR_LEDGER_SECRET_BUG" for f in j_req.prior_findings)
    # No duplicated delta diff for app/guard.py and untouched caller context is included
    assert j_req.diff_text.count("diff --git a/app/guard.py b/app/guard.py") == 1
    assert "# Incremental Delta Diff" in j_req.diff_text
    assert "# Candidate File Context: app/caller.py" in j_req.diff_text

    # Judge prompt leads with sha_r0..sha_r1 ahead of base_sha..sha_r1
    j_prompt = build_review_prompt(j_req)
    assert j_prompt.index(f"{sha_r0} {sha_r1} -- <path>") < j_prompt.index(
        f"{base_sha} {sha_r1} -- <path>"
    )
    assert "pre-existing unchanged defect in a touched file" in j_prompt

    # 3. Deleted-guard boundary harm, dual-anchor caller, and retained ledger stay blocking
    by_title = {f.title: f for f in res.findings}
    del_guard = by_title["Deleted path traversal boundary guard"]
    assert del_guard.disposition == FindingDisposition.ACTIVE
    assert del_guard.severity == FindingSeverity.BLOCKER
    assert by_title["Untouched caller crashes with TypeError on None"].disposition == (
        FindingDisposition.ACTIVE
    )
    assert by_title["Untouched caller crashes with TypeError on None"].severity == (
        FindingSeverity.MAJOR
    )
    assert by_title["PRIOR_LEDGER_SECRET_BUG"].disposition == FindingDisposition.ACTIVE
    assert by_title["PRIOR_LEDGER_SECRET_BUG"].severity == FindingSeverity.BLOCKER

    # 4. Missing-context candidate in incremental Council Judge is preserved unadjudicated
    judge_calls_missing: list[ReviewRequest] = []
    agy_no_call = _ScriptedRunner(
        runner_kind="antigravity",
        model="Gemini Neon",
        on_review=lambda req, _stop: (
            judge_calls_missing.append(req) or ReviewResult(summary="unexpected", findings=[])
        ),
    )
    missing_cand = _mk_finding(
        "f-missing-ctx",
        run_id="run-miss",
        round_num=1,
        severity=FindingSeverity.MAJOR,
        file_path="app/guard.py",
        line=1,
        title="Candidate whose delta hunk is unavailable",
    )
    out_findings, out_verdicts, _ms, _logs, miss_summary = orch._run_council_judge_pass(
        [missing_cand],
        raw_candidates=[missing_cand],
        grounding_logs=[],
        run_id="run-miss",
        spec=spec,
        worktree_path=repo,
        base_sha=base_sha,
        head_sha=sha_r1,
        round_num=1,
        stage="converge",
        diff_text="",
        changed_files=["app/guard.py"],
        prev_head_sha=sha_r0,
        use_delta=True,
        allow_worktree_head=False,
        untracked_files=(),
        effective_review_timeout=60,
        active_policy=ReviewPolicyConfig(skeptic_verifier_mode="auto"),
        stop_event=None,
        council_result=None,
        council_member_targets=(
            BoundCouncilTarget("configured", 0, m_agy, agy_no_call, "/bin/agy"),
        ),
        protected_finding_ids=(),
        delta_diff_text="",
    )
    assert judge_calls_missing == []
    assert out_verdicts == []
    assert out_findings[0].disposition == FindingDisposition.ACTIVE
    assert out_findings[0].severity == FindingSeverity.MAJOR
    assert miss_summary is not None
    assert miss_summary.unadjudicated_finding_ids == ["f-missing-ctx"]
    assert miss_summary.unadjudicated_reasons == {"f-missing-ctx": "missing_context"}
