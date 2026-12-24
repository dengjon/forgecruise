"""Comprehensive unit & integration tests for unified multi-seat Council review (FEAT-057)."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from forgecruise.ade.orca import OrcaAgentRunner
from forgecruise.config import (
    ConfigError,
    CouncilMemberConfig,
    CouncilPolicyConfig,
    HostKind,
    LocalOverridesConfig,
    ProjectConfig,
    ReviewPolicyConfig,
    RunnerKind,
    deep_merge_config_dicts,
    load_config,
)
from forgecruise.council import (
    SEAT_CATALOG,
    CouncilExecutionPlan,
    CouncilTriggerReason,
    CouncilVerdict,
    PromotionMatchSource,
    ResolvedCouncilMember,
    build_engine_seat_spec,
    detect_promotion_pr,
    execute_council_seats,
    resolve_council_execution_plan,
    resolve_pr_council_trigger,
    resolve_spec_council_trigger,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.engine._convergence_ops import build_post_convergence_pr_context
from forgecruise.engine._planner_rules import has_verified_open_pr_for_resume
from forgecruise.engine._review_ops import persist_annotated_findings
from forgecruise.engine.convergence import ConvergenceConfig
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CheckStatus,
    CodeAnchor,
    CodingRequest,
    CodingResult,
    FindingDisposition,
    FindingSeverity,
    FindingVerificationVerdict,
    HandoffStage,
    LedgerResolutionVerdict,
    Lesson,
    NeedsHumanGate,
    PullRequestInfo,
    PullRequestState,
    ReasoningEffort,
    ReviewCompletionStatus,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    ReviewScopePolicy,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecKind,
    SpecStatus,
    StepKind,
    StepStatus,
)
from forgecruise.review import ReadOnlyReviewViolationError
from forgecruise.runners._protocol import TransientRunnerError
from forgecruise.runners.antigravity import AntigravityRunner
from forgecruise.runners.codex import CodexRunner
from forgecruise.runners.mock import MockRunner
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox
from pydantic import ValidationError


def _run_events(store: RuntimeStore, run_id: str) -> list[Any]:
    return [ev for ev in store.list_events() if ev.run_id == run_id]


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
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "app").mkdir(parents=True, exist_ok=True)
    (repo / "app" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    for branch in branches:
        _git(repo, "branch", branch)
    return repo


def _make_engine(
    repo: Path,
    *,
    config: ProjectConfig | None = None,
    runner: Any | None = None,
    review_runner: Any | None = None,
    converge_runner: Any | None = None,
    converge_review_runner: Any | None = None,
    skeptic_verifier_runner: Any | None = None,
    council_member_runners: list[Any] | None = None,
    host: Any | None = None,
    agent_call_semaphore: threading.Semaphore | None = None,
) -> tuple[WorkflowEngine, FilesystemSpecStore, RuntimeStore, GitWorktreeSandbox, Any]:
    cfg = config or ProjectConfig(
        host=HostKind.LOCAL,
        default_verify_cmd="true",
        protected_branches=["main", "master", "release/*"],
    )
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    store = RuntimeStore(repo / ".forgecruise" / "state" / "runtime.db")
    sandbox = GitWorktreeSandbox(
        repo,
        protected_paths=cfg.protected_paths,
        worktrees_root=repo / ".forgecruise" / "state" / "worktrees",
        state_dir=repo / ".forgecruise" / "state",
    )
    eff_runner = runner or MockRunner()
    eff_host = host or LocalGitAdapter(repo, store)
    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=eff_runner,
        host=eff_host,
        review_runner=review_runner,
        converge_runner=converge_runner,
        converge_review_runner=converge_review_runner,
        skeptic_verifier_runner=skeptic_verifier_runner,
        council_member_runners=council_member_runners,
        agent_call_semaphore=agent_call_semaphore,
    )
    return engine, spec_store, store, sandbox, eff_host


def _ready_spec(
    spec_store: FilesystemSpecStore,
    *,
    spec_id: str = "FEAT-100",
    slug: str = "council-test",
    target_branch: str = "main",
    allowed_paths: list[str] | None = None,
    review_model: str | None = None,
    review_effort: ReasoningEffort | None = None,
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
        review_model=review_model,
        review_effort=review_effort,
    )
    return spec_store.save_spec(created.model_copy(update={"status": SpecStatus.READY}))


def _fake_agy_proc(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
    envelope = {
        "event": "result",
        "result": {
            "status": "SUCCESS",
            "response": json.dumps({"summary": "agy clean", "findings": []}),
            "structured_output": {"summary": "agy clean", "findings": []},
        },
    }
    return subprocess.CompletedProcess(
        args=argv, returncode=0, stdout=json.dumps(envelope) + "\n", stderr=""
    )


def _fake_codex_proc(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
    line = json.dumps({"text": json.dumps({"summary": "codex clean", "findings": []})})
    return subprocess.CompletedProcess(args=argv, returncode=0, stdout=line + "\n", stderr="")


class _RecordingReviewRunner:
    """Thread-safe recording runner supporting scripted findings, failures, and delays."""

    def __init__(
        self,
        *,
        name: str = "recorder",
        findings_fn: Any | None = None,
        on_review: Any | None = None,
        mutate_worktree_on_seat: str | None = None,
    ) -> None:
        self.name = name
        self.findings_fn = findings_fn
        self.on_review = on_review
        self.mutate_worktree_on_seat = mutate_worktree_on_seat
        self.coding_calls: list[tuple[CodingRequest, list[Lesson]]] = []
        self.review_calls: list[ReviewRequest] = []
        self._lock = threading.Lock()

    def run_coding(
        self,
        request: CodingRequest,
        lessons: list[Lesson],
        *,
        stop_event: threading.Event | None = None,
    ) -> CodingResult:
        _ = stop_event
        with self._lock:
            self.coding_calls.append((request, list(lessons)))
        target = request.worktree_path / "app" / f"change_r{request.round_num}.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"ROUND = {request.round_num}\n", encoding="utf-8")
        return CodingResult(summary=f"coded round {request.round_num}", duration_ms=10)

    def run_review(
        self,
        request: ReviewRequest,
        *,
        stop_event: threading.Event | None = None,
    ) -> ReviewResult:
        with self._lock:
            self.review_calls.append(request)
        if self.mutate_worktree_on_seat and self.mutate_worktree_on_seat in request.run_id:
            (request.worktree_path / "mutated.tmp").write_text("oops\n", encoding="utf-8")
        if self.on_review is not None:
            res = self.on_review(request, stop_event)
            if isinstance(res, ReviewResult):
                return res
        if self.findings_fn is not None:
            findings = self.findings_fn(request)
            return ReviewResult(summary=f"{self.name} done", findings=findings, duration_ms=15)
        return ReviewResult(summary=f"{self.name} clean", findings=[], duration_ms=15)


# ======================================================================
# 1. Config & Heterogeneous Model Matrix
# ======================================================================


def test_council_policy_defaults_bounds_and_validation() -> None:
    cfg = ProjectConfig()
    council = cfg.review_policy.council
    assert council.mode == "auto"
    assert council.seats == 3
    assert council.max_parallel_seats == 3
    assert council.on_protected_branches is True
    assert council.on_promotion is True
    assert council.auto_detect_peer_runner is True
    assert council.members == []

    # Bounds
    for bad_seats in (0, 6):
        with pytest.raises(ValidationError):
            CouncilPolicyConfig(seats=bad_seats)
    for bad_par in (0, 6):
        with pytest.raises(ValidationError):
            CouncilPolicyConfig(max_parallel_seats=bad_par)

    # Reject orca and mock in CouncilMemberConfig
    for bad_runner in ("orca", "mock", RunnerKind.ORCA, RunnerKind.MOCK):
        with pytest.raises(ValidationError):
            CouncilMemberConfig.model_validate({"runner": bad_runner})

    # Reject empty/whitespace/control-char models; trim valid models
    for bad_model in ("", "   ", "model\nname", "bad\x00model", "bad\x7fmodel"):
        with pytest.raises(ValidationError):
            CouncilMemberConfig(runner=RunnerKind.ANTIGRAVITY, model=bad_model)

    trimmed = CouncilMemberConfig.model_validate(
        {"runner": "Antigravity", "model": "  Gemini Neon  ", "effort": "HIGH"}
    )
    assert trimmed.runner == RunnerKind.ANTIGRAVITY
    assert trimmed.model == "Gemini Neon"
    assert trimmed.effort == ReasoningEffort.HIGH

    # Same-CLI multi-model entries allowed when len(members) <= seats
    multi_same = CouncilPolicyConfig(
        seats=3,
        members=[
            CouncilMemberConfig(runner=RunnerKind.ANTIGRAVITY, model="Gemini Neon"),
            CouncilMemberConfig(runner=RunnerKind.ANTIGRAVITY, model="Gemini Carbon"),
        ],
    )
    assert len(multi_same.members) == 2

    # Reject len(members) > seats
    with pytest.raises(ValidationError):
        CouncilPolicyConfig(
            seats=1,
            members=[
                CouncilMemberConfig(runner=RunnerKind.ANTIGRAVITY, model="Gemini Neon"),
                CouncilMemberConfig(runner=RunnerKind.CODEX, model="astra-6.3"),
            ],
        )


def test_council_config_layering_null_empty_members_and_non_mapping_errors(tmp_path: Path) -> None:
    base = {
        "review_policy": {
            "council": {
                "mode": "blocking",
                "seats": 4,
                "members": [
                    {"runner": "antigravity", "model": "Gemini Neon", "effort": "high"},
                    {"runner": "codex", "model": "astra-6.3", "effort": "medium"},
                ],
            }
        }
    }
    # Explicit members: [] restores automatic selection while keeping seats=4
    merged_empty = deep_merge_config_dicts(base, {"review_policy": {"council": {"members": []}}})
    cfg_empty = ProjectConfig.model_validate(merged_empty)
    assert cfg_empty.review_policy.council.seats == 4
    assert cfg_empty.review_policy.council.members == []

    # Explicit council: null resets to default CouncilPolicyConfig()
    merged_null = deep_merge_config_dicts(base, {"review_policy": {"council": None}})
    cfg_null = ProjectConfig.model_validate(merged_null)
    assert cfg_null.review_policy.council == CouncilPolicyConfig()

    # Non-mapping council raises ConfigError cleanly
    with pytest.raises(ConfigError):
        deep_merge_config_dicts(base, {"review_policy": {"council": "blocking"}})
    with pytest.raises(ConfigError):
        ProjectConfig.model_validate({"review_policy": {"council": True}})

    # local.yaml partial overlay with 4 members works cleanly with config.yaml seats=4
    cfg_dir = tmp_path / ".forgecruise"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.yaml").write_text(
        "review_policy:\n  council:\n    mode: blocking\n    seats: 4\n",
        encoding="utf-8",
    )
    (cfg_dir / "local.yaml").write_text(
        "review_policy:\n  council:\n    members:\n"
        "      - runner: antigravity\n        model: Gemini Neon\n"
        "      - runner: codex\n        model: astra-6.3\n"
        "      - runner: antigravity\n        model: Gemini Carbon\n"
        "      - runner: codex\n        model: o3\n",
        encoding="utf-8",
    )
    loaded = load_config(tmp_path)
    assert loaded.review_policy.council.seats == 4
    assert len(loaded.review_policy.council.members) == 4
    # Direct LocalOverridesConfig check rejects bad council types
    with pytest.raises(ConfigError):
        LocalOverridesConfig.model_validate({"review_policy": {"council": 123}})


def test_heterogeneous_real_runners_argv_and_zero_cross_cli_leakage(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    captured_argvs: list[list[str]] = []
    lock = threading.Lock()

    def _capture_agy(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        with lock:
            captured_argvs.append(list(argv))
        return _fake_agy_proc(argv, **kwargs)

    def _capture_codex(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        with lock:
            captured_argvs.append(list(argv))
        return _fake_codex_proc(argv, **kwargs)

    agy_runner = AntigravityRunner(
        agy_bin="/usr/bin/agy",
        model="Gemini Neon",
        effort=ReasoningEffort.HIGH,
        runner_fn=_capture_agy,
    )
    codex_runner = CodexRunner(
        codex_bin="/usr/bin/codex",
        model="astra-6.3",
        effort=ReasoningEffort.MEDIUM,
        runner_fn=_capture_codex,
    )

    cfg = ProjectConfig(
        host=HostKind.LOCAL,
        default_verify_cmd="true",
        review_model="SHOULD-NOT-LEAK-CONFIG",
        review_effort=ReasoningEffort.XHIGH,
        review_policy=ReviewPolicyConfig(
            skeptic_verifier_mode="off",
            council=CouncilPolicyConfig(
                mode="auto",
                seats=2,
                members=[
                    CouncilMemberConfig(
                        runner=RunnerKind.ANTIGRAVITY,
                        model="Gemini Neon",
                        effort=ReasoningEffort.HIGH,
                    ),
                    CouncilMemberConfig(
                        runner=RunnerKind.CODEX,
                        model="astra-6.3",
                        effort=ReasoningEffort.MEDIUM,
                    ),
                ],
            ),
        ),
    )
    engine, spec_store, store, _sandbox, _host = _make_engine(
        repo,
        config=cfg,
        council_member_runners=[agy_runner, codex_runner],
    )
    spec = _ready_spec(
        spec_store,
        target_branch="main",
        review_model="SHOULD-NOT-LEAK-SPEC",
        review_effort=ReasoningEffort.MAX,
    )
    run = engine.execute_spec(spec)
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert len(captured_argvs) == 2

    agy_calls = [argv for argv in captured_argvs if argv[0] == "/usr/bin/agy"]
    codex_calls = [argv for argv in captured_argvs if argv[0] == "/usr/bin/codex"]
    assert len(agy_calls) == 1
    assert len(codex_calls) == 1
    assert "--model" in agy_calls[0]
    assert agy_calls[0][agy_calls[0].index("--model") + 1] == "Gemini Neon"
    assert agy_calls[0][agy_calls[0].index("--effort") + 1] == "high"
    assert "astra-6.3" not in agy_calls[0]
    assert "SHOULD-NOT-LEAK-SPEC" not in agy_calls[0]
    assert "SHOULD-NOT-LEAK-CONFIG" not in agy_calls[0]

    assert "-m" in codex_calls[0]
    assert codex_calls[0][codex_calls[0].index("-m") + 1] == "astra-6.3"
    assert "model_reasoning_effort=medium" in codex_calls[0]
    assert "Gemini Neon" not in codex_calls[0]
    assert "SHOULD-NOT-LEAK-SPEC" not in codex_calls[0]
    assert "SHOULD-NOT-LEAK-CONFIG" not in codex_calls[0]


def test_missing_explicit_member_fails_honestly_vs_auto_peer_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    spec = SpecContract(
        id="FEAT-101",
        slug="peer-test",
        title="Peer test",
        kind=SpecKind.FEAT,
        status=SpecStatus.READY,
        target_branch="main",
        allowed_paths=["app/"],
    )

    # 1. Auto mode on MockRunner with empty members -> off and NEVER probes PATH
    probed: list[str] = []

    def _spy_which(name: str) -> str | None:
        probed.append(name)
        return f"/usr/bin/{name}"

    mock_plan = resolve_council_execution_plan(
        config=ProjectConfig(),
        spec=spec,
        stage="converge",
        primary_runner=MockRunner(),
        which_fn=_spy_which,
    )
    assert not mock_plan.is_active
    assert probed == []

    # 2. Empty members with CodexRunner + auto_detect_peer_runner=True:
    #    peer available -> [codex(primary), antigravity(model=None, effort=None)]
    codex_primary = CodexRunner(
        codex_bin="/usr/bin/codex", model="astra-6.3", effort=ReasoningEffort.HIGH
    )
    plan_with_peer = resolve_council_execution_plan(
        config=ProjectConfig(),
        spec=spec,
        stage="converge",
        primary_runner=codex_primary,
        primary_model="astra-6.3",
        primary_effort=ReasoningEffort.HIGH,
        which_fn=lambda name: "/usr/bin/agy" if name == "agy" else None,
    )
    assert plan_with_peer.is_active
    assert plan_with_peer.effective_mode == "blocking"
    assert len(plan_with_peer.members) == 2
    assert plan_with_peer.members[0].runner_kind == "codex"
    assert plan_with_peer.members[0].model == "astra-6.3"
    assert plan_with_peer.members[1].runner_kind == "antigravity"
    assert plan_with_peer.members[1].model is None
    assert plan_with_peer.members[1].effort is None
    assert plan_with_peer.members[1].source == "auto_peer"

    # Peer unavailable -> graceful fallback to [primary]
    plan_no_peer = resolve_council_execution_plan(
        config=ProjectConfig(),
        spec=spec,
        stage="converge",
        primary_runner=codex_primary,
        which_fn=lambda _name: None,
    )
    assert plan_no_peer.is_active
    assert len(plan_no_peer.members) == 1
    assert plan_no_peer.members[0].runner_kind == "codex"

    # 3. Missing explicit configured member CLI fails closed (never substitutes sibling runner)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    agy_ok = AntigravityRunner(agy_bin="/usr/bin/agy", runner_fn=_fake_agy_proc)
    missing_codex = CodexRunner(codex_bin="nonexistent-codex-bin")
    cfg = ProjectConfig(
        host=HostKind.LOCAL,
        default_verify_cmd="true",
        review_policy=ReviewPolicyConfig(
            skeptic_verifier_mode="off",
            council=CouncilPolicyConfig(
                mode="blocking",
                seats=2,
                members=[
                    CouncilMemberConfig(runner=RunnerKind.ANTIGRAVITY, model="Gemini Neon"),
                    CouncilMemberConfig(runner=RunnerKind.CODEX, model="astra-6.3"),
                ],
            ),
        ),
    )
    engine, spec_store, store, _sandbox, _host = _make_engine(
        repo,
        config=cfg,
        council_member_runners=[agy_ok, missing_codex],
    )
    ready = _ready_spec(spec_store, spec_id="FEAT-102", target_branch="main")
    run = engine.execute_spec(ready)
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    council_events = [
        ev for ev in _run_events(store, run.id) if ev.event_type == "review.council_completed"
    ]
    assert len(council_events) == 1
    assert council_events[0].payload["verdict"] == CouncilVerdict.INCOMPLETE.value


def test_orca_and_mismatched_council_runners_rejected_unconditionally(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    cfg = ProjectConfig(
        host=HostKind.LOCAL,
        default_verify_cmd="true",
        review_policy=ReviewPolicyConfig(
            council=CouncilPolicyConfig(
                mode="blocking",
                seats=2,
                members=[
                    CouncilMemberConfig(runner=RunnerKind.ANTIGRAVITY),
                    CouncilMemberConfig(runner=RunnerKind.CODEX),
                ],
            )
        ),
    )
    with pytest.raises(ValueError, match="Orca"):
        _make_engine(repo, config=cfg, council_member_runners=[OrcaAgentRunner(), CodexRunner()])

    with pytest.raises(ValueError, match="configured as 'antigravity'"):
        _make_engine(repo, config=cfg, council_member_runners=[CodexRunner(), CodexRunner()])


# ======================================================================
# 2. Trigger & Entrypoint Matrix
# ======================================================================


def test_dispatch_runs_zero_council_and_single_pass_full_runs_one_council(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    rec = _RecordingReviewRunner()
    cfg = ProjectConfig(
        host=HostKind.LOCAL,
        default_verify_cmd="true",
        review_policy=ReviewPolicyConfig(
            skeptic_verifier_mode="off",
            council=CouncilPolicyConfig(mode="blocking", seats=3),
        ),
    )
    engine, spec_store, store, _sandbox, _host = _make_engine(
        repo, config=cfg, runner=rec, review_runner=rec
    )

    # Dispatch stage -> 0 Council runs (only 1 ordinary review call)
    s_disp = _ready_spec(spec_store, spec_id="FEAT-110", slug="disp-test", target_branch="main")
    r_disp = engine.dispatch_spec(s_disp)
    assert r_disp.phase == RunPhase.HANDED_OFF
    assert len(rec.review_calls) == 1
    assert not any(
        ev.event_type == "review.council_completed" for ev in _run_events(store, r_disp.id)
    )

    # Single-pass run_full_stage -> exactly 1 Council run (3 seats)
    rec.review_calls.clear()
    s_full = _ready_spec(spec_store, spec_id="FEAT-111", slug="full-test", target_branch="main")
    r_full = engine.execute_spec(s_full)
    assert r_full.phase == RunPhase.NEEDS_HUMAN
    assert r_full.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert len(rec.review_calls) == 3
    council_evs = [
        ev for ev in _run_events(store, r_full.id) if ev.event_type == "review.council_completed"
    ]
    assert len(council_evs) == 1
    assert council_evs[0].payload["trigger"] == CouncilTriggerReason.PROTECTED_BRANCH.value


def test_two_pass_run_full_stage_after_dispatch_autofix_still_runs_full_council(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    dispatch_seen: list[ReviewRequest] = []
    converge_seen: list[ReviewRequest] = []

    def _dispatch_review(req: ReviewRequest, _stop: Any) -> ReviewResult:
        dispatch_seen.append(req)
        if req.review_mode == ReviewMode.LEDGER_AUDIT:
            return ReviewResult(
                summary="ledger resolved",
                findings=[],
                ledger_resolutions=[
                    LedgerResolutionVerdict(
                        finding_id=item.id,
                        status="resolved",
                        rationale="Fixed in dispatch round 1.",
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
                duration_ms=10,
            )
        if req.round_num == 0:
            return ReviewResult(
                summary="disp round 0 found issue",
                findings=[
                    ReviewFinding(
                        id="d-r0-f1",
                        run_id=req.run_id,
                        round_num=0,
                        severity=FindingSeverity.MAJOR,
                        category="correctness",
                        file_path="app/change_r0.py",
                        line=1,
                        title="Needs dispatch fix",
                        detail="Fix in dispatch round 1.",
                        evidence_trace="app/change_r0.py:1",
                    )
                ],
                duration_ms=10,
            )
        return ReviewResult(summary="disp clean", findings=[], duration_ms=10)

    def _converge_findings(req: ReviewRequest) -> list[ReviewFinding]:
        converge_seen.append(req)
        return []

    dispatch_runner = _RecordingReviewRunner(name="disp", on_review=_dispatch_review)
    converge_runner = _RecordingReviewRunner(name="conv", findings_fn=_converge_findings)

    # Distinct dispatch_verify_cmd vs converge_verify_cmd forces two-pass run_full_stage!
    cfg = ProjectConfig(
        host=HostKind.LOCAL,
        dispatch_verify_cmd="true",
        converge_verify_cmd="python3 -c 'pass'",
        review_policy=ReviewPolicyConfig(
            skeptic_verifier_mode="off",
            council=CouncilPolicyConfig(mode="blocking", seats=3),
        ),
    )
    engine, spec_store, store, _sandbox, _host = _make_engine(
        repo,
        config=cfg,
        runner=dispatch_runner,
        review_runner=dispatch_runner,
        converge_runner=converge_runner,
        converge_review_runner=converge_runner,
    )
    spec = _ready_spec(spec_store, spec_id="FEAT-112", slug="two-pass", target_branch="main")
    run = engine.execute_spec(spec)
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    # Dispatch ran round 0 FULL + round 1 LEDGER_AUDIT/DELTA_ATTACK;
    # converge starts at round_num=1 with prev_head_sha=None and still runs FULL Council.
    assert [req.review_mode for req in dispatch_seen] == [
        ReviewMode.FULL,
        ReviewMode.LEDGER_AUDIT,
        ReviewMode.DELTA_ATTACK,
    ]
    assert len(converge_seen) == 3
    assert all(req.round_num == 1 and req.review_mode == ReviewMode.FULL for req in converge_seen)
    council_evs = [
        ev for ev in _run_events(store, run.id) if ev.event_type == "review.council_completed"
    ]
    assert len(council_evs) == 1
    assert council_evs[0].payload["round"] == 1


def test_promotion_non_protected_protected_dedupe_and_flags(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, branches=("test/basic_func_v0.0.1", "feat/wave1"))
    _git(repo, "checkout", "feat/wave1")
    (repo / "app" / "wave1.py").write_text("WAVE = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feat: wave1 work")
    _git(repo, "checkout", "main")

    # 1. Promotion targeting non-protected `test/basic_func_v0.0.1` triggers Council (`promotion`)
    rec = _RecordingReviewRunner()
    cfg = ProjectConfig(
        host=HostKind.LOCAL,
        default_verify_cmd="true",
        protected_branches=["main"],
        review_policy=ReviewPolicyConfig(
            skeptic_verifier_mode="off",
            council=CouncilPolicyConfig(mode="blocking", seats=3),
        ),
    )
    engine, spec_store, store, _sandbox, _host = _make_engine(
        repo, config=cfg, runner=rec, review_runner=rec
    )
    promo_non_prot = spec_store.create_promotion_spec(
        promote_from="feat/wave1",
        target_branch="test/basic_func_v0.0.1",
        spec_id="PROMOTE-001",
        wait_for_branch_specs=False,
    )
    promo_non_prot = spec_store.save_spec(
        promo_non_prot.model_copy(update={"status": SpecStatus.READY})
    )
    assert resolve_spec_council_trigger(cfg, promo_non_prot) == CouncilTriggerReason.PROMOTION
    run1 = engine.execute_promotion(promo_non_prot)
    assert run1.phase == RunPhase.MERGED
    assert len([c for c in rec.review_calls if c.review_mode == ReviewMode.FULL]) == 3
    assert (
        len([c for c in rec.review_calls if c.review_mode == ReviewMode.FINAL_BLOCKER_AUDIT]) == 1
    )
    evs1 = [ev for ev in _run_events(store, run1.id) if ev.event_type == "review.council_completed"]
    assert len(evs1) == 1
    assert evs1[0].payload["trigger"] == CouncilTriggerReason.PROMOTION.value

    # 2. PROTECTED_PROMOTION double trigger (feat/wave2 -> main) executes Council ONCE
    _git(repo, "checkout", "-b", "feat/wave2", "main")
    (repo / "app" / "wave2.py").write_text("WAVE = 2\n", encoding="utf-8")
    _git(repo, "add", "app/wave2.py")
    _git(repo, "commit", "-m", "feat: wave2 work")
    _git(repo, "checkout", "main")

    rec.review_calls.clear()
    promo_prot = spec_store.create_promotion_spec(
        promote_from="feat/wave2",
        target_branch="main",
        spec_id="PROMOTE-002",
        wait_for_branch_specs=False,
    )
    promo_prot = spec_store.save_spec(promo_prot.model_copy(update={"status": SpecStatus.READY}))
    assert resolve_spec_council_trigger(cfg, promo_prot) == CouncilTriggerReason.PROTECTED_PROMOTION
    run2 = engine.execute_promotion(promo_prot)
    assert run2.phase == RunPhase.NEEDS_HUMAN
    assert run2.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert len([c for c in rec.review_calls if c.review_mode == ReviewMode.FULL]) == 3
    assert (
        len([c for c in rec.review_calls if c.review_mode == ReviewMode.FINAL_BLOCKER_AUDIT]) == 1
    )
    evs2 = [ev for ev in _run_events(store, run2.id) if ev.event_type == "review.council_completed"]
    assert len(evs2) == 1
    assert evs2[0].payload["trigger"] == CouncilTriggerReason.PROTECTED_PROMOTION.value

    # 3. integration_review=False skips BOTH blocking & advisory Council
    for idx, mode in enumerate(("blocking", "advisory"), start=3):
        bname = f"feat/wave{idx}"
        _git(repo, "checkout", "-b", bname, "main")
        (repo / "app" / f"wave{idx}.py").write_text(f"WAVE = {idx}\n", encoding="utf-8")
        _git(repo, "add", f"app/wave{idx}.py")
        _git(repo, "commit", "-m", f"feat: wave{idx} work")
        _git(repo, "checkout", "main")

        rec_skip = _RecordingReviewRunner()
        cfg_skip = cfg.model_copy(
            update={
                "review_policy": ReviewPolicyConfig(
                    skeptic_verifier_mode="off",
                    council=CouncilPolicyConfig(mode=mode, seats=3),
                )
            }
        )
        eng_skip, ss_skip, st_skip, _sb, _h = _make_engine(
            repo, config=cfg_skip, runner=rec_skip, review_runner=rec_skip
        )
        p_skip = ss_skip.create_promotion_spec(
            promote_from=bname,
            target_branch="main",
            spec_id=f"PROMOTE-01{idx}",
            integration_review=False,
            wait_for_branch_specs=False,
        )
        p_skip = ss_skip.save_spec(p_skip.model_copy(update={"status": SpecStatus.READY}))
        r_skip = eng_skip.execute_promotion(p_skip)
        assert r_skip.phase == RunPhase.NEEDS_HUMAN
        assert r_skip.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert len(rec_skip.review_calls) == 0
        assert not any(
            ev.event_type == "review.council_completed" for ev in _run_events(st_skip, r_skip.id)
        )

    # 4. promotion_autofix=False pauses immediately on blocking Council findings without autofix
    _git(repo, "checkout", "-b", "feat/wave5", "main")
    (repo / "app" / "wave5.py").write_text("WAVE = 5\n", encoding="utf-8")
    _git(repo, "add", "app/wave5.py")
    _git(repo, "commit", "-m", "feat: wave5 work")
    _git(repo, "checkout", "main")

    def _blocking_finding(req: ReviewRequest) -> list[ReviewFinding]:
        if "correctness" in req.run_id:
            return [
                ReviewFinding(
                    id="f1",
                    run_id=req.run_id,
                    round_num=0,
                    severity=FindingSeverity.BLOCKER,
                    category="correctness",
                    file_path="app/wave5.py",
                    line=1,
                    title="Promotion regression",
                    detail="Breaks API.",
                    evidence_trace="app/wave5.py:1",
                )
            ]
        return []

    rec_no_af = _RecordingReviewRunner(findings_fn=_blocking_finding)
    cfg_no_af = cfg.model_copy(update={"promotion_autofix": False})
    eng_no_af, ss_no_af, _st, _sb, _h = _make_engine(
        repo, config=cfg_no_af, runner=rec_no_af, review_runner=rec_no_af
    )
    p_no_af = ss_no_af.create_promotion_spec(
        promote_from="feat/wave5",
        target_branch="main",
        spec_id="PROMOTE-020",
        wait_for_branch_specs=False,
    )
    p_no_af = ss_no_af.save_spec(p_no_af.model_copy(update={"status": SpecStatus.READY}))
    r_no_af = eng_no_af.execute_promotion(p_no_af)
    assert r_no_af.phase == RunPhase.NEEDS_HUMAN
    assert r_no_af.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert len(rec_no_af.coding_calls) == 0


def test_verification_fingerprint_invalidation_and_dispatch_converge_profile_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    cfg = ProjectConfig(
        host=HostKind.LOCAL,
        default_verify_cmd="true",
        protected_branches=["main"],
        review_policy=ReviewPolicyConfig(
            council=CouncilPolicyConfig(
                mode="blocking",
                seats=2,
                members=[
                    CouncilMemberConfig(runner=RunnerKind.ANTIGRAVITY, model="Gemini Neon"),
                    CouncilMemberConfig(runner=RunnerKind.CODEX, model="astra-6.3"),
                ],
            )
        ),
    )
    engine, spec_store, _store, _sandbox, _host = _make_engine(repo, config=cfg)
    spec = _ready_spec(spec_store, spec_id="FEAT-120", target_branch="main")

    # resolve_review_profile remains equal between dispatch & converge (single-pass intact!)
    assert engine.runtime.resolve_review_profile(
        stage="dispatch", spec=spec
    ) == engine.runtime.resolve_review_profile(stage="converge", spec=spec)

    # verification_fingerprint differs between dispatch (no Council) and converge (Council active)
    fp_dispatch = engine.runtime.verification_fingerprint(spec, "a" * 40, stage="dispatch")
    fp_converge = engine.runtime.verification_fingerprint(spec, "a" * 40, stage="converge")
    assert fp_dispatch != fp_converge

    # Changing protected_branches invalidates fingerprint
    engine.runtime.config = cfg.model_copy(update={"protected_branches": ["release/*"]})
    fp_unprot = engine.runtime.verification_fingerprint(spec, "a" * 40, stage="converge")
    assert fp_unprot != fp_converge

    # Swapping member order invalidates fingerprint
    swapped_cfg = cfg.model_copy(
        update={
            "review_policy": ReviewPolicyConfig(
                council=CouncilPolicyConfig(
                    mode="blocking",
                    seats=2,
                    members=[
                        CouncilMemberConfig(runner=RunnerKind.CODEX, model="astra-6.3"),
                        CouncilMemberConfig(runner=RunnerKind.ANTIGRAVITY, model="Gemini Neon"),
                    ],
                )
            )
        }
    )
    engine.runtime.config = swapped_cfg
    fp_swapped = engine.runtime.verification_fingerprint(spec, "a" * 40, stage="converge")
    assert fp_swapped != fp_converge

    # Peer runner availability changes invalidate fingerprint when members is empty
    codex_runner = CodexRunner(codex_bin="/usr/bin/codex")
    cfg_auto = ProjectConfig(
        host=HostKind.LOCAL,
        protected_branches=["main"],
        review_policy=ReviewPolicyConfig(council=CouncilPolicyConfig(mode="blocking", seats=2)),
    )
    eng_peer, _ss, _st, _sb, _h = _make_engine(
        repo, config=cfg_auto, runner=codex_runner, review_runner=codex_runner
    )
    monkeypatch.setattr("shutil.which", lambda _n: None)
    fp_no_peer = eng_peer.runtime.verification_fingerprint(spec, "a" * 40, stage="converge")
    monkeypatch.setattr("shutil.which", lambda n: "/usr/bin/agy" if n == "agy" else None)
    fp_with_peer = eng_peer.runtime.verification_fingerprint(spec, "a" * 40, stage="converge")
    assert fp_no_peer != fp_with_peer


def test_valid_resume_skips_council_and_ci_failure_recovery_runs_full_council(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    rec = _RecordingReviewRunner()
    cfg = ProjectConfig(
        host=HostKind.LOCAL,
        default_verify_cmd="true",
        protected_branches=["main"],
        review_policy=ReviewPolicyConfig(
            skeptic_verifier_mode="off",
            council=CouncilPolicyConfig(mode="blocking", seats=3),
        ),
    )

    class _CiFlippingHost(LocalGitAdapter):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.fail_sha: str | None = None

        def get_pull_request(
            self, *, branch_name: str, pr_number: int | None = None
        ) -> PullRequestInfo | None:
            pr = super().get_pull_request(branch_name=branch_name, pr_number=pr_number)
            if pr is None:
                return None
            if self.fail_sha and pr.head_sha == self.fail_sha:
                return pr.model_copy(
                    update={"checks_status": CheckStatus.FAILED, "checks_summary": "CI flake"}
                )
            return pr

    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    store = RuntimeStore(repo / ".forgecruise" / "state" / "runtime.db")
    host = _CiFlippingHost(repo, store)
    sandbox = GitWorktreeSandbox(
        repo,
        protected_paths=cfg.protected_paths,
        worktrees_root=repo / ".forgecruise" / "state" / "worktrees",
        state_dir=repo / ".forgecruise" / "state",
    )
    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=rec,
        review_runner=rec,
        host=host,
    )
    spec = _ready_spec(spec_store, spec_id="FEAT-121", target_branch="main")

    # Initial execute -> passes Council and awaits PR approval
    first_run = engine.execute_spec(spec)
    assert first_run.phase == RunPhase.NEEDS_HUMAN
    assert len(rec.review_calls) == 3
    verified_sha = first_run.head_sha
    assert verified_sha is not None

    # 1. Valid resume (`resume_verified_head_sha=verified_sha`) skips Council cleanly
    rec.review_calls.clear()
    existing_pr = host.get_pull_request(
        branch_name=first_run.branch_name, pr_number=first_run.pr_number
    )
    resumed = engine.converge_spec(spec, pr=existing_pr, resume_verified_head_sha=verified_sha)
    assert resumed.phase == RunPhase.NEEDS_HUMAN
    assert len(rec.review_calls) == 0

    # 2. Skipped-check recovery where remote CI fails -> autofix -> FULL Council.
    rec.review_calls.clear()
    host.fail_sha = verified_sha
    recovered = engine.converge_spec(spec, pr=existing_pr, resume_verified_head_sha=verified_sha)
    assert recovered.phase == RunPhase.NEEDS_HUMAN
    assert recovered.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert len(rec.review_calls) == 3
    assert all(req.review_mode == ReviewMode.FULL for req in rec.review_calls)


def test_drift_autofix_uses_delta_verify_and_external_merge_skips_advisory(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    rec = _RecordingReviewRunner()
    cfg = ProjectConfig(
        host=HostKind.LOCAL,
        default_verify_cmd="true",
        protected_branches=["main"],
        review_policy=ReviewPolicyConfig(
            skeptic_verifier_mode="off",
            council=CouncilPolicyConfig(mode="blocking", seats=3),
        ),
    )
    engine, spec_store, store, sandbox, host = _make_engine(
        repo, config=cfg, runner=rec, review_runner=rec
    )
    spec = _ready_spec(spec_store, spec_id="FEAT-122", target_branch="main")
    wt, base_sha = sandbox.prepare_worktree(spec.id, "fc/FEAT-122-drift", "main")
    (wt / "app" / "x.py").write_text("X = 1\n", encoding="utf-8")
    prev_head = sandbox.commit_all(wt, "feat: initial")
    (wt / "app" / "x.py").write_text("X = 2\n", encoding="utf-8")
    cur_head = sandbox.commit_all(wt, "fix: drift")
    run = store.create_run(
        RunRecord(
            id=store.next_run_id(),
            spec_id=spec.id,
            phase=RunPhase.CODING,
            stage=RunStage.CONVERGE,
            branch_name="fc/FEAT-122-drift",
            target_branch="main",
            worktree_path=str(wt),
            base_sha=base_sha,
            head_sha=cur_head,
        )
    )
    from forgecruise.engine._coding import SpecImmutabilityGuard

    conv_cfg = ConvergenceConfig(
        stage="converge",
        handoff_stage=HandoffStage.CONVERGE,
        max_autofix_rounds=2,
        verify_cmd="true",
        coding_runner=rec,
        review_runner=rec,
        commit_round0=False,
    )
    out = engine.convergence.run(
        spec=spec,
        run=run,
        worktree_path=wt,
        base_sha=base_sha,
        cfg=conv_cfg,
        active_lessons=[],
        immutability_guard=SpecImmutabilityGuard(spec_store, spec),
        initial_round=1,
        initial_prev_head_sha=prev_head,
    )
    assert out.passed
    # Drift re-entry with prev_head_sha uses split delta review (1 primary DELTA_ATTACK call,
    # NOT 3 Council seats; empty ledger skips LEDGER_AUDIT)
    assert len(rec.review_calls) == 1
    assert rec.review_calls[0].review_mode == ReviewMode.DELTA_ATTACK

    # External merge skips Advisory Council
    class _ExternallyMergedHost(LocalGitAdapter):
        def get_pull_request(
            self, *, branch_name: str, pr_number: int | None = None
        ) -> PullRequestInfo | None:
            pr = super().get_pull_request(branch_name=branch_name, pr_number=pr_number)
            if pr is None:
                return None
            return pr.model_copy(
                update={"state": PullRequestState.MERGED, "merge_sha": pr.head_sha}
            )

    rec_adv = _RecordingReviewRunner()
    cfg_adv = cfg.model_copy(
        update={
            "review_policy": ReviewPolicyConfig(
                skeptic_verifier_mode="off",
                council=CouncilPolicyConfig(mode="advisory", seats=3),
            )
        }
    )
    st_adv = RuntimeStore(repo / ".forgecruise" / "state" / "adv_ext.db")
    h_adv = _ExternallyMergedHost(repo, st_adv)
    eng_adv = WorkflowEngine(
        repo_root=repo,
        config=cfg_adv,
        spec_store=spec_store,
        store=st_adv,
        sandbox=sandbox,
        runner=rec_adv,
        review_runner=rec_adv,
        host=h_adv,
    )
    s_ext = _ready_spec(spec_store, spec_id="FEAT-123", slug="ext-merge", target_branch="main")
    r_ext = eng_adv.execute_spec(s_ext)
    assert r_ext.phase == RunPhase.MERGED
    # Only the ordinary round-0 primary review ran; Advisory Council was skipped on external_merge
    assert len(rec_adv.review_calls) == 1
    assert not any(
        ev.event_type == "review.council_completed" for ev in _run_events(st_adv, r_ext.id)
    )


# ======================================================================
# 3. Convergence, Concurrency & Failure Matrix
# ======================================================================


def test_round0_council_autofix_round1_delta_and_full_scope_multi_round(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    primary_calls: list[ReviewRequest] = []
    seat_calls: list[tuple[str, ReviewRequest]] = []

    def _primary_review(req: ReviewRequest, _stop: Any) -> ReviewResult:
        primary_calls.append(req)
        if req.review_mode == ReviewMode.LEDGER_AUDIT:
            return ReviewResult(
                summary="ledger resolved",
                findings=[],
                ledger_resolutions=[
                    LedgerResolutionVerdict(
                        finding_id=item.id,
                        status="resolved",
                        rationale="Fixed in round 1.",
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
                duration_ms=10,
            )
        return ReviewResult(summary="delta clean", findings=[], duration_ms=10)

    def _seat_a_review(req: ReviewRequest, _stop: Any) -> ReviewResult:
        seat_calls.append(("seat_a", req))
        if req.round_num == 0:
            return ReviewResult(
                summary="found bug",
                findings=[
                    ReviewFinding(
                        id="sa-f1",
                        run_id=req.run_id,
                        round_num=0,
                        severity=FindingSeverity.MAJOR,
                        category="correctness",
                        file_path="app/change_r0.py",
                        line=1,
                        title="Needs fix on round 0",
                        detail="Fix round 0.",
                        evidence_trace="app/change_r0.py:1",
                    )
                ],
                duration_ms=10,
            )
        return ReviewResult(summary="seat_a clean", findings=[], duration_ms=10)

    def _seat_b_review(req: ReviewRequest, _stop: Any) -> ReviewResult:
        seat_calls.append(("seat_b", req))
        return ReviewResult(summary="seat_b clean", findings=[], duration_ms=10)

    primary = _RecordingReviewRunner(name="primary", on_review=_primary_review)
    seat_a = _RecordingReviewRunner(name="seat_a", on_review=_seat_a_review)
    seat_b = _RecordingReviewRunner(name="seat_b", on_review=_seat_b_review)

    cfg = ProjectConfig(
        host=HostKind.LOCAL,
        default_verify_cmd="true",
        review_model="primary-model",
        review_effort=ReasoningEffort.LOW,
        review_policy=ReviewPolicyConfig(
            scope_policy=ReviewScopePolicy.FROZEN_DELTA,
            skeptic_verifier_mode="off",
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
                        model="astra-6.3",
                        effort=ReasoningEffort.MEDIUM,
                    ),
                ],
            ),
        ),
    )
    engine, spec_store, store, _sandbox, _host = _make_engine(
        repo,
        config=cfg,
        runner=primary,
        review_runner=primary,
        council_member_runners=[seat_a, seat_b],
    )
    spec = _ready_spec(spec_store, spec_id="FEAT-130", target_branch="main")
    run = engine.execute_spec(spec)
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    # Round 0 ran 2 Council seats -> AutoFix -> Round 1 ran split delta on primary reviewer!
    assert len(seat_calls) == 2
    assert [req.review_mode for req in primary_calls] == [
        ReviewMode.LEDGER_AUDIT,
        ReviewMode.DELTA_ATTACK,
    ]
    assert all(req.model == "primary-model" for req in primary_calls)
    assert all(req.effort == ReasoningEffort.LOW for req in primary_calls)

    # ReviewScopePolicy.FULL: Round 1 ALSO runs Council (4 seat calls total, 0 delta calls).
    primary_calls.clear()
    seat_calls.clear()
    cfg_full = cfg.model_copy(
        update={
            "review_policy": cfg.review_policy.model_copy(
                update={"scope_policy": ReviewScopePolicy.FULL}
            )
        }
    )
    eng_full, ss_full, _st, _sb, _h = _make_engine(
        repo,
        config=cfg_full,
        runner=primary,
        review_runner=primary,
        council_member_runners=[seat_a, seat_b],
    )
    spec_full = _ready_spec(ss_full, spec_id="FEAT-131", slug="full-scope", target_branch="main")
    run_full = eng_full.execute_spec(spec_full)
    assert run_full.phase == RunPhase.NEEDS_HUMAN
    assert len(seat_calls) == 4
    assert len(primary_calls) == 0


def test_evidence_downgrade_and_skeptic_verifier_refute_and_failsafe_after_council(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)

    def _council_findings(req: ReviewRequest) -> list[ReviewFinding]:
        if "correctness" in req.run_id:
            return [
                # No evidence_trace and no line -> downgraded by enforce_evidence_requirement
                ReviewFinding(
                    id="f-no-ev",
                    run_id=req.run_id,
                    round_num=0,
                    severity=FindingSeverity.MAJOR,
                    category="correctness",
                    file_path="app/change_r0.py",
                    line=None,
                    title="Speculative finding",
                    detail="No trace.",
                    evidence_trace="",
                ),
                # Has evidence -> sent to Skeptic Verifier
                ReviewFinding(
                    id="f-ev",
                    run_id=req.run_id,
                    round_num=0,
                    severity=FindingSeverity.MAJOR,
                    category="correctness",
                    file_path="app/change_r0.py",
                    line=1,
                    title="Real candidate",
                    detail="Check me.",
                    evidence_trace="app/change_r0.py:1 -> issue",
                ),
            ]
        return []

    class _RefutingSkeptic:
        def run_coding(self, *args: Any, **kwargs: Any) -> CodingResult:
            raise AssertionError("not used")

        def run_review(self, request: ReviewRequest, **_kwargs: Any) -> ReviewResult:
            assert request.review_mode == ReviewMode.SKEPTIC_VERIFY
            verdicts = [
                FindingVerificationVerdict(
                    finding_id=f.id,
                    confirmed=False,
                    rationale="False positive verified against source.",
                )
                for f in request.prior_findings
            ]
            return ReviewResult(summary="refuted", findings=[], verdicts=verdicts, duration_ms=5)

    class _CrashingSkeptic:
        def run_coding(self, *args: Any, **kwargs: Any) -> CodingResult:
            raise AssertionError("not used")

        def run_review(self, request: ReviewRequest, **_kwargs: Any) -> ReviewResult:
            raise RuntimeError("skeptic crashed")

    # 1. Evidence downgrade + Skeptic refutation -> Council passes cleanly!
    rec = _RecordingReviewRunner(findings_fn=_council_findings)
    cfg = ProjectConfig(
        host=HostKind.LOCAL,
        default_verify_cmd="true",
        review_policy=ReviewPolicyConfig(
            require_evidence_trace=True,
            skeptic_verifier_mode="blocking_only",
            council=CouncilPolicyConfig(mode="blocking", seats=2),
        ),
    )
    eng1, ss1, st1, _sb1, _h1 = _make_engine(
        repo,
        config=cfg,
        runner=rec,
        review_runner=rec,
        skeptic_verifier_runner=_RefutingSkeptic(),
    )
    s1 = _ready_spec(ss1, spec_id="FEAT-135", slug="skeptic-refute", target_branch="main")
    r1 = eng1.execute_spec(s1)
    assert r1.phase == RunPhase.NEEDS_HUMAN
    assert r1.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    events1 = _run_events(st1, r1.id)
    assert any(ev.event_type == "review.skeptic_verified" for ev in events1)
    council_ev = next(ev for ev in events1 if ev.event_type == "review.council_completed")
    assert council_ev.payload["verdict"] == CouncilVerdict.READY_TO_MERGE.value
    findings1 = st1.list_findings(r1.id)
    assert any(f.disposition == FindingDisposition.REFUTED_BY_VERIFIER for f in findings1)

    # 2. Skeptic crash -> fail-safe preserves blocking finding -> trips circuit breaker.
    cfg_fail = cfg.model_copy(update={"max_autofix_rounds": 0})
    eng2, ss2, st2, _sb2, _h2 = _make_engine(
        repo,
        config=cfg_fail,
        runner=rec,
        review_runner=rec,
        skeptic_verifier_runner=_CrashingSkeptic(),
    )
    s2 = _ready_spec(ss2, spec_id="FEAT-136", slug="skeptic-crash", target_branch="main")
    r2 = eng2.execute_spec(s2)
    assert r2.phase == RunPhase.NEEDS_HUMAN
    assert r2.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    council_ev2 = next(
        ev for ev in _run_events(st2, r2.id) if ev.event_type == "review.council_completed"
    )
    assert council_ev2.payload["verdict"] == CouncilVerdict.DO_NOT_MERGE_RECOMMENDED.value


@pytest.mark.parametrize("fail_all", [False, True])
def test_blocking_council_partial_and_all_seat_failure_redacts_and_trips_cb(
    tmp_path: Path, fail_all: bool
) -> None:
    repo = _init_repo(tmp_path)
    secret_tok = "ghp_" + ("z" * 24)

    def _on_review(req: ReviewRequest, _stop: Any) -> ReviewResult:
        if fail_all or "security_invariants" in req.run_id:
            raise RuntimeError(f"seat crashed with leaked token {secret_tok}")
        return ReviewResult(summary="ok", findings=[], duration_ms=10)

    rec = _RecordingReviewRunner(on_review=_on_review)
    cfg = ProjectConfig(
        host=HostKind.LOCAL,
        default_verify_cmd="true",
        review_policy=ReviewPolicyConfig(
            skeptic_verifier_mode="off",
            council=CouncilPolicyConfig(mode="blocking", seats=3),
        ),
    )
    posted_comments: list[str] = []

    class _CommentCapturingHost(LocalGitAdapter):
        def post_comment(self, *, pr_number: int, body: str) -> None:
            posted_comments.append(body)
            super().post_comment(pr_number=pr_number, body=body)

    st = RuntimeStore(repo / ".forgecruise" / "state" / "cb.db")
    host = _CommentCapturingHost(repo, st)
    ss = FilesystemSpecStore(repo / "specs", repo_root=repo)
    sb = GitWorktreeSandbox(
        repo,
        protected_paths=cfg.protected_paths,
        worktrees_root=repo / ".forgecruise" / "state" / "worktrees",
        state_dir=repo / ".forgecruise" / "state",
    )
    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=ss,
        store=st,
        sandbox=sb,
        runner=rec,
        review_runner=rec,
        host=host,
    )
    spec = _ready_spec(ss, spec_id=f"FEAT-14{'1' if fail_all else '0'}", target_branch="main")
    run = engine.execute_spec(spec)
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    # Never auto-fixed from partial results
    assert len(rec.coding_calls) == 1
    assert secret_tok not in (run.status_reason or "")
    council_evs = [
        ev for ev in _run_events(st, run.id) if ev.event_type == "review.council_completed"
    ]
    assert len(council_evs) == 1
    assert council_evs[0].payload["verdict"] == CouncilVerdict.INCOMPLETE.value
    assert secret_tok not in council_evs[0].message
    assert secret_tok not in json.dumps(council_evs[0].payload)
    # Exactly 1 unified redacted Council PR comment posted
    assert len(posted_comments) == 1
    assert secret_tok not in posted_comments[0]
    assert "[REDACTED]" in posted_comments[0]
    assert CouncilVerdict.INCOMPLETE.value in posted_comments[0]


def test_semaphore_no_deadlock_transient_retry_release_and_immediate_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    monkeypatch.setattr("forgecruise.review._REVIEW_RETRY_DELAYS", (0.05, 0.05))

    # 1. max_concurrent_agent_calls=1 with 3 seats + TransientRunnerError backoff releasing slot
    active_count = 0
    max_active = 0
    attempts: dict[str, int] = {}
    lock = threading.Lock()

    def _transient_then_ok(req: ReviewRequest, _stop: Any) -> ReviewResult:
        nonlocal active_count, max_active
        with lock:
            active_count += 1
            max_active = max(max_active, active_count)
            attempts[req.run_id] = attempts.get(req.run_id, 0) + 1
            attempt = attempts[req.run_id]
        try:
            if "correctness" in req.run_id and attempt == 1:
                raise TransientRunnerError("rate limited")
            time.sleep(0.02)
            return ReviewResult(summary="ok", findings=[], duration_ms=20)
        finally:
            with lock:
                active_count -= 1

    rec = _RecordingReviewRunner(on_review=_transient_then_ok)
    cfg = ProjectConfig(
        host=HostKind.LOCAL,
        default_verify_cmd="true",
        max_concurrent_agent_calls=1,
        review_policy=ReviewPolicyConfig(
            skeptic_verifier_mode="off",
            council=CouncilPolicyConfig(mode="blocking", seats=3, max_parallel_seats=3),
        ),
    )
    engine, spec_store, _store, _sandbox, _host = _make_engine(
        repo, config=cfg, runner=rec, review_runner=rec
    )
    spec = _ready_spec(spec_store, spec_id="FEAT-150", target_branch="main")
    run = engine.execute_spec(spec)
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert max_active == 1

    # 2. Immediate cancellation on stop_event does NOT degrade to INCOMPLETE or deadlock
    stop_event = threading.Event()
    started = threading.Event()

    def _blocking_until_stop(req: ReviewRequest, stop: Any) -> ReviewResult:
        started.set()
        while stop is not None and not stop.is_set():
            time.sleep(0.01)
        raise RuntimeError("cancelled inside seat")

    rec_cancel = _RecordingReviewRunner(on_review=_blocking_until_stop)
    eng_c, ss_c, st_c, sb_c, _h_c = _make_engine(
        repo, config=cfg, runner=rec_cancel, review_runner=rec_cancel
    )
    spec_c = _ready_spec(ss_c, spec_id="FEAT-151", slug="cancel-test", target_branch="main")
    wt, base_sha = sb_c.prepare_worktree(spec_c.id, "fc/FEAT-151-cancel", "main")
    (wt / "app" / "c.py").write_text("C = 1\n", encoding="utf-8")
    head_sha = sb_c.commit_all(wt, "feat: cancel test")

    def _trigger_cancel() -> None:
        started.wait(timeout=3.0)
        stop_event.set()

    canceller = threading.Thread(target=_trigger_cancel, daemon=True)
    canceller.start()
    plan = eng_c.runtime.resolve_council_plan(spec_c, stage="converge", review_runner=rec_cancel)
    orch = eng_c.runtime.get_review_orchestrator(rec_cancel)
    with pytest.raises(RuntimeError, match="cancelled"):
        orch.execute_review(
            run_id="run-cancel",
            spec=spec_c,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text="diff",
            changed_files=["app/c.py"],
            stage="converge",
            council_plan=plan,
            stop_event=stop_event,
        )
    canceller.join(timeout=3.0)
    # Must NOT raise CouncilIncompleteError
    assert not any(
        ev.event_type == "review.council_completed" for ev in _run_events(st_c, "run-cancel")
    )


def test_read_only_worktree_mutation_overrides_ordinary_seat_errors(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)

    def _error_after_mutate(req: ReviewRequest, _stop: Any) -> ReviewResult:
        if "security_invariants" in req.run_id:
            raise RuntimeError("ordinary seat failure")
        return ReviewResult(summary="ok", findings=[], duration_ms=5)

    rec = _RecordingReviewRunner(
        on_review=_error_after_mutate, mutate_worktree_on_seat="correctness"
    )
    cfg = ProjectConfig(
        host=HostKind.LOCAL,
        default_verify_cmd="true",
        review_policy=ReviewPolicyConfig(
            skeptic_verifier_mode="off",
            council=CouncilPolicyConfig(mode="blocking", seats=2),
        ),
    )
    engine, spec_store, _store, sandbox, _host = _make_engine(
        repo, config=cfg, runner=rec, review_runner=rec
    )
    spec = _ready_spec(spec_store, spec_id="FEAT-155", target_branch="main")
    wt, base_sha = sandbox.prepare_worktree(spec.id, "fc/FEAT-155-ro", "main")
    (wt / "app" / "ro.py").write_text("RO = 1\n", encoding="utf-8")
    head_sha = sandbox.commit_all(wt, "feat: ro")
    plan = engine.runtime.resolve_council_plan(spec, stage="converge", review_runner=rec)
    orch = engine.runtime.get_review_orchestrator(rec)

    with pytest.raises(ReadOnlyReviewViolationError):
        orch.execute_review(
            run_id="run-ro",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text="diff",
            changed_files=["app/ro.py"],
            stage="converge",
            council_plan=plan,
        )


def test_advisory_council_isolation_lagging_pr_comment_and_fail_closed_guards(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    posted_comments: list[str] = []

    class _TrackingHost(LocalGitAdapter):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.lag_pr_head = False

        def get_pull_request(
            self, *, branch_name: str, pr_number: int | None = None
        ) -> PullRequestInfo | None:
            pr = super().get_pull_request(branch_name=branch_name, pr_number=pr_number)
            if pr is None:
                return None
            if self.lag_pr_head:
                return pr.model_copy(update={"head_sha": "0" * 40})
            return pr

        def post_comment(self, *, pr_number: int, body: str) -> None:
            posted_comments.append(body)
            super().post_comment(pr_number=pr_number, body=body)

    # 1. Advisory Council with blocking finding + partial seat failure:
    #    non-blocking, ZERO StepKind.REVIEW or review_findings writes, planner recovery intact!
    def _advisory_review(req: ReviewRequest, _stop: Any) -> ReviewResult:
        if "advisory" in req.run_id:
            if "security_invariants" in req.run_id:
                raise RuntimeError("advisory seat error")
            return ReviewResult(
                summary="advisory note",
                findings=[
                    ReviewFinding(
                        id="adv-f1",
                        run_id=req.run_id,
                        round_num=0,
                        severity=FindingSeverity.BLOCKER,
                        category="correctness",
                        file_path="app/change_r0.py",
                        line=1,
                        title="Advisory blocker should not write to DB",
                        detail="Advisory only.",
                        evidence_trace="app/change_r0.py:1",
                    )
                ],
                duration_ms=10,
            )
        # Ordinary primary review passes cleanly
        return ReviewResult(summary="primary clean", findings=[], duration_ms=10)

    rec = _RecordingReviewRunner(on_review=_advisory_review)
    cfg = ProjectConfig(
        host=HostKind.LOCAL,
        default_verify_cmd="true",
        protected_branches=["main"],
        review_policy=ReviewPolicyConfig(
            skeptic_verifier_mode="off",
            council=CouncilPolicyConfig(mode="advisory", seats=2),
        ),
    )
    st = RuntimeStore(repo / ".forgecruise" / "state" / "adv.db")
    host = _TrackingHost(repo, st)
    ss = FilesystemSpecStore(repo / "specs", repo_root=repo)
    sb = GitWorktreeSandbox(
        repo,
        protected_paths=cfg.protected_paths,
        worktrees_root=repo / ".forgecruise" / "state" / "worktrees",
        state_dir=repo / ".forgecruise" / "state",
    )
    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=ss,
        store=st,
        sandbox=sb,
        runner=rec,
        review_runner=rec,
        host=host,
    )
    spec = _ready_spec(ss, spec_id="FEAT-160", slug="advisory-iso", target_branch="main")
    run = engine.execute_spec(spec)
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    # Only 1 StepKind.REVIEW (primary review), ZERO Advisory findings in blocking table!
    review_steps = [s for s in st.list_steps(run.id) if s.kind == StepKind.REVIEW]
    assert len(review_steps) == 1
    assert st.list_findings(run.id) == []
    # Emitted advisory review.council_completed + posted Advisory PR comment
    adv_evs = [ev for ev in _run_events(st, run.id) if ev.event_type == "review.council_completed"]
    assert len(adv_evs) == 1
    assert adv_evs[0].payload["mode"] == "advisory"
    assert adv_evs[0].payload["verdict"] == CouncilVerdict.INCOMPLETE.value
    assert any("ForgeCruise Council Review (Advisory" in c for c in posted_comments)

    # Planner recovery (`has_verified_open_pr_for_resume`) stays clean when run is retried/aborted!
    aborted = st.update_run(run.model_copy(update={"phase": RunPhase.ABORTED}))
    resumed_check = has_verified_open_pr_for_resume(engine.runtime, spec, aborted, {})
    assert resumed_check is not None
    assert resumed_check[2] is True

    # 2. Lagging remote PR head skips Advisory PR comment without blocking
    posted_comments.clear()
    host.lag_pr_head = True
    spec_lag = _ready_spec(ss, spec_id="FEAT-161", slug="advisory-lag", target_branch="main")
    run_lag = engine.execute_spec(spec_lag)
    assert run_lag.phase == RunPhase.NEEDS_HUMAN
    assert run_lag.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert not any("ForgeCruise Council Review (Advisory" in c for c in posted_comments)
    host.lag_pr_head = False

    # 3. Advisory Council fails closed on worktree mutation (no verification recorded!)
    rec_mut = _RecordingReviewRunner(mutate_worktree_on_seat="advisory-seat-1")
    eng_mut = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=ss,
        store=st,
        sandbox=sb,
        runner=rec_mut,
        review_runner=rec_mut,
        host=host,
    )
    spec_mut = _ready_spec(ss, spec_id="FEAT-162", slug="advisory-mut", target_branch="main")
    run_mut = eng_mut.execute_spec(spec_mut)
    assert run_mut.phase == RunPhase.NEEDS_HUMAN
    assert run_mut.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "mutated read-only worktree" in (run_mut.status_reason or "")
    assert not st.verification_matches(
        run_mut.id, eng_mut.runtime.verification_fingerprint(spec_mut, run_mut.head_sha)
    )

    # 4. Advisory Council fails closed on hard cancellation (stop_event)
    stop_ev = threading.Event()

    def _cancel_on_advisory(req: ReviewRequest, _stop: Any) -> ReviewResult:
        if "advisory" in req.run_id:
            stop_ev.set()
            raise RuntimeError("cancelled during advisory")
        return ReviewResult(summary="primary ok", findings=[], duration_ms=5)

    rec_can = _RecordingReviewRunner(on_review=_cancel_on_advisory)
    eng_can = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=ss,
        store=st,
        sandbox=sb,
        runner=rec_can,
        review_runner=rec_can,
        host=host,
    )
    spec_can = _ready_spec(ss, spec_id="FEAT-163", slug="advisory-cancel", target_branch="main")
    run_can = eng_can.execute_spec(spec_can, stop_event=stop_ev)
    assert run_can.phase == RunPhase.NEEDS_HUMAN
    assert run_can.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert not st.verification_matches(
        run_can.id, eng_can.runtime.verification_fingerprint(spec_can, run_can.head_sha)
    )


def test_two_pass_same_round_pr_report_context_isolates_stage_findings(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    engine, spec_store, store, _sandbox, _host = _make_engine(repo)
    spec = _ready_spec(spec_store, spec_id="FEAT-170", target_branch="main")
    run = store.create_run(
        RunRecord(
            id="run-two-pass-1",
            spec_id=spec.id,
            phase=RunPhase.VERIFYING,
            stage=RunStage.FULL,
            branch_name="fc/FEAT-170-test",
            target_branch="main",
            head_sha="a" * 40,
        )
    )
    engine.runtime.record_step(
        run.id, 1, StepKind.REVIEW, StepStatus.PASSED, "dispatch round 1 passed"
    )
    engine.runtime.record_step(
        run.id, 1, StepKind.REVIEW, StepStatus.PASSED, "converge round 1 passed"
    )
    engine.runtime.record_step(run.id, 1, StepKind.VERIFY, StepStatus.PASSED, "verify passed")

    # Dispatch had a major finding on round 1; Converge had 1 non-blocking nit on round 1.
    persist_annotated_findings(
        engine.runtime,
        run.id,
        1,
        [
            ReviewFinding(
                id="disp-1",
                run_id=run.id,
                round_num=1,
                severity=FindingSeverity.MAJOR,
                category="correctness",
                file_path="app/a.py",
                line=1,
                title="Dispatch-only finding",
                detail="Should not leak into converge stats.",
            )
        ],
        stage="dispatch",
    )
    persist_annotated_findings(
        engine.runtime,
        run.id,
        1,
        [
            ReviewFinding(
                id="conv-1",
                run_id=run.id,
                round_num=1,
                severity=FindingSeverity.NIT,
                category="style",
                file_path="app/a.py",
                line=2,
                title="Converge nit",
                detail="Non-blocking converge note.",
            )
        ],
        stage="converge",
    )

    ctx = build_post_convergence_pr_context(
        engine.runtime,
        spec=spec,
        run=run,
        pr=None,
        base_sha="b" * 40,
        head_sha="a" * 40,
        diff_text="",
        changed_files=["app/a.py"],
        round_num=1,
        stage="converge",
        verify_cmd="true",
        verify_mode="worktree",
        skip_review=False,
        review_label="Independent Review",
        check_remote_ci=False,
    )
    assert ctx.review_blocking_count == 0
    assert ctx.review_non_blocking_count == 1

    # Also verify converge with 0 findings at same round_num does not leak dispatch findings
    run2 = store.create_run(
        RunRecord(
            id="run-two-pass-2",
            spec_id=spec.id,
            phase=RunPhase.VERIFYING,
            stage=RunStage.FULL,
            branch_name="fc/FEAT-170-test2",
            target_branch="main",
            head_sha="a" * 40,
        )
    )
    engine.runtime.record_step(run2.id, 0, StepKind.REVIEW, StepStatus.PASSED, "converge clean")
    persist_annotated_findings(
        engine.runtime,
        run2.id,
        0,
        [
            ReviewFinding(
                id="disp-zero-1",
                run_id=run2.id,
                round_num=0,
                severity=FindingSeverity.MINOR,
                category="style",
                file_path="app/a.py",
                line=1,
                title="Dispatch minor",
                detail="Should not leak when converge had 0 findings.",
            )
        ],
        stage="dispatch",
    )
    ctx2 = build_post_convergence_pr_context(
        engine.runtime,
        spec=spec,
        run=run2,
        pr=None,
        base_sha="b" * 40,
        head_sha="a" * 40,
        diff_text="",
        changed_files=["app/a.py"],
        round_num=0,
        stage="converge",
        verify_cmd="true",
        verify_mode="worktree",
        skip_review=False,
        review_label="Independent Review",
        check_remote_ci=False,
    )
    assert ctx2.review_blocking_count == 0
    assert ctx2.review_non_blocking_count == 0


def test_seat_catalog_canonical_five_charters() -> None:
    assert [seat.seat_id for seat in SEAT_CATALOG] == [
        "correctness",
        "security_invariants",
        "tests_regression",
        "api_compatibility",
        "maintainability_scope",
    ]


@pytest.mark.parametrize(
    ("bad_status", "incomplete_reason", "summary", "expected_snippet"),
    [
        (
            ReviewCompletionStatus.INCOMPLETE,
            "Tier-1 diff truncated with leaked ghp_aaaaaaaaaaaaaaaaaaaaaaaa",
            "ignored summary",
            "Tier-1 diff truncated",
        ),
        (
            ReviewCompletionStatus.FAILED,
            None,
            "Reviewer crashed internally with ghp_bbbbbbbbbbbbbbbbbbbbbbbb",
            "Reviewer crashed internally",
        ),
    ],
)
def test_non_complete_seat_review_result_fails_closed_in_unit_and_engine(
    tmp_path: Path,
    bad_status: ReviewCompletionStatus,
    incomplete_reason: str | None,
    summary: str,
    expected_snippet: str,
) -> None:
    repo = _init_repo(tmp_path)
    plan = CouncilExecutionPlan(
        trigger=CouncilTriggerReason.PROTECTED_BRANCH,
        effective_mode="blocking",
        seats=2,
        max_parallel_seats=2,
        members=(ResolvedCouncilMember(runner_kind="mock", source="primary"),),
    )

    def _on_review(req: ReviewRequest, _stop: Any) -> ReviewResult:
        if "security_invariants" in req.run_id:
            return ReviewResult(
                summary=summary,
                findings=[],
                completion_status=bad_status,
                incomplete_reason=incomplete_reason,
                duration_ms=15,
            )
        return ReviewResult(summary="seat ok", findings=[], duration_ms=10)

    rec = _RecordingReviewRunner(on_review=_on_review)
    spec = SpecContract(
        id="FEAT-180",
        title="Non-complete seat check",
        kind=SpecKind.FEAT,
        target_branch="main",
        body_markdown="## Goal\nCheck fail-closed completion status.\n",
    )
    exec_res = execute_council_seats(
        plan=plan,
        run_id="run-non-complete",
        round_num=0,
        worktree_path=repo,
        base_sha="a" * 40,
        head_sha="b" * 40,
        diff_text="diff",
        changed_files=["app/x.py"],
        timeout_sec=60,
        build_seat_spec_fn=lambda charter, member: build_engine_seat_spec(
            spec,
            charter,
            trigger=CouncilTriggerReason.PROTECTED_BRANCH,
            member_model=member.model,
            member_effort=member.effort,
        ),
        runner_for_member_fn=lambda _idx, _member: rec,
    )
    assert exec_res.complete is False
    assert exec_res.verdict == CouncilVerdict.INCOMPLETE
    assert exec_res.merged_result.completion_status == ReviewCompletionStatus.INCOMPLETE
    assert exec_res.merged_result.incomplete_reason == exec_res.error_summary
    assert exec_res.merged_result.passed is False
    assert expected_snippet in exec_res.error_summary
    assert "ghp_" not in exec_res.error_summary
    failed_seat = next(
        s for s in exec_res.seat_results if s.charter.seat_id == "security_invariants"
    )
    assert failed_seat.status == "error"
    assert failed_seat.review_result is None
    assert failed_seat.error is not None and expected_snippet in failed_seat.error
    assert "ghp_" not in failed_seat.error

    # Full Blocking Council engine run must fail closed and trip circuit breaker (no autofix)
    rec_eng = _RecordingReviewRunner(on_review=_on_review)
    cfg = ProjectConfig(
        host=HostKind.LOCAL,
        default_verify_cmd="true",
        protected_branches=["main"],
        review_policy=ReviewPolicyConfig(
            skeptic_verifier_mode="off",
            council=CouncilPolicyConfig(mode="blocking", seats=2),
        ),
    )
    engine, spec_store, store, _sandbox, _host = _make_engine(
        repo, config=cfg, runner=rec_eng, review_runner=rec_eng
    )
    spec_eng = _ready_spec(
        spec_store,
        spec_id=f"FEAT-18{'1' if bad_status == ReviewCompletionStatus.INCOMPLETE else '2'}",
        slug=f"non-complete-{bad_status.value}",
        target_branch="main",
    )
    run = engine.execute_spec(spec_eng)
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert len(rec_eng.coding_calls) == 1
    assert "ghp_" not in (run.status_reason or "")
    council_evs = [
        ev for ev in _run_events(store, run.id) if ev.event_type == "review.council_completed"
    ]
    assert len(council_evs) == 1
    assert council_evs[0].payload["verdict"] == CouncilVerdict.INCOMPLETE.value
    assert council_evs[0].payload["succeeded_seats"] == 1
    assert council_evs[0].payload["failed_seats"] == 1


def test_archived_promotion_spec_allows_explicit_cli_flag_on_recurring_branch_pair(
    tmp_path: Path,
) -> None:
    store = FilesystemSpecStore(tmp_path / "specs", repo_root=tmp_path)
    for target, sid in (("test/basic_func_v0.0.1", "PROMOTE-001"), ("main", "PROMOTE-002")):
        saved = store.save_spec(
            SpecContract(
                id=sid,
                slug=f"{sid.lower()}-wave",
                title=f"Promote wave ({sid})",
                kind=SpecKind.FEAT,
                status=SpecStatus.READY,
                promote_from="dev",
                target_branch=target,
                wait_for_branch_specs=False,
                spec_review=False,
                body_markdown="## Goal\nPromote dev wave.\n",
            )
        )
        store.archive_spec(saved.id)

    cfg = ProjectConfig(protected_branches=["main"])

    # Without --promotion, archived history still fails closed on non-protected branch
    no_flag = detect_promotion_pr(
        title="Second dev wave",
        body="## Summary (ELI5)\nRoutine wave.\n",
        head_ref_name="dev",
        base_ref_name="test/basic_func_v0.0.1",
        spec_store=store,
        explicit_promotion=False,
    )
    assert no_flag.is_promotion is False
    assert no_flag.conflict_error is not None and "archived" in no_flag.conflict_error.lower()

    # With --promotion and no title PROMOTE-* ID, non-protected branch resolves EXPLICIT_CLI cleanly
    with_flag = resolve_pr_council_trigger(
        cfg,
        title="Second dev wave",
        body="## Summary (ELI5)\nRoutine wave.\n",
        head_ref_name="dev",
        base_ref_name="test/basic_func_v0.0.1",
        spec_store=store,
        explicit_promotion=True,
    )
    assert with_flag.error is None
    assert with_flag.trigger == CouncilTriggerReason.PROMOTION
    assert with_flag.promotion.is_promotion is True
    assert with_flag.promotion.source == PromotionMatchSource.EXPLICIT_CLI
    assert with_flag.promotion.matched_spec_id is None

    # Protected target branch with archived wave + --promotion resolves PROTECTED_PROMOTION
    with_flag_prot = resolve_pr_council_trigger(
        cfg,
        title="Second dev wave to main",
        body="## Summary (ELI5)\nRoutine wave.\n",
        head_ref_name="dev",
        base_ref_name="main",
        spec_store=store,
        explicit_promotion=True,
    )
    assert with_flag_prot.error is None
    assert with_flag_prot.trigger == CouncilTriggerReason.PROTECTED_PROMOTION
    assert with_flag_prot.promotion.is_promotion is True
    assert with_flag_prot.promotion.source == PromotionMatchSource.EXPLICIT_CLI
    assert with_flag_prot.promotion.matched_spec_id is None
