"""Unit tests for the dedicated 0-Lessons Evidence Auditor & Skeptic (FEAT-087)."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from forgecruise.ade.orca import OrcaAgentRunner
from forgecruise.config import (
    OrcaConfig,
    RunnerKind,
)
from forgecruise.harness.lessons import FilesystemLessonStore, LessonInjector
from forgecruise.models import (
    Lesson,
    LessonStatus,
    NeedsHumanGate,
    RunPhase,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.research.audit import (
    ReplayEvaluationPlan,
    ReplayMetricSummary,
    ResearchAuditResult,
    ScenarioFixture,
)
from forgecruise.research.evidence_auditor import (
    MAX_EVIDENCE_DIFF_EXCERPT_CHARS,
    MAX_EVIDENCE_REPORT_EXCERPT_CHARS,
    EvidenceAuditConfigError,
    HeadlessEvidenceSchemaAdapter,
    MockEvidenceSchemaAdapter,
    compile_sealed_evidence_packet,
    resolve_evidence_audit_adapters,
    run_evidence_audit_and_skeptic,
)
from forgecruise.research.exchange import (
    EventsReadResult,
    SealedArtifactBundle,
    SealedFileRecord,
)
from forgecruise.research.models import (
    FeasibilityTask,
    ResearchArtifact,
    ResearchArtifactBundle,
    ResearchBudget,
    ResearchContract,
    ResearchRequest,
    ResearchVerdict,
    compute_research_bundle_sha,
    compute_research_request_sha,
)
from forgecruise.runners._protocol import RunnerTimeoutError
from forgecruise.runners.antigravity import AntigravityRunner
from forgecruise.runners.codex import CodexRunner

DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
DIGEST_C = "c" * 64
BASE_OID = "1" * 40


def _make_sample_context(
    tmp_path: Path,
    *,
    det_finding: str = "supported",
    reusable_patch: bool = True,
    report_text: str = "Observed clean gain on holdout benchmark.\n",
    diff_text: str = (
        "--- a/app/algo.py\n+++ b/app/algo.py\n@@ -1 +1 @@\n-SCORE = 1.0\n+SCORE = 2.0\n"
    ),
) -> tuple[
    ResearchRequest,
    SpecContract,
    SealedArtifactBundle,
    ResearchAuditResult,
    ReplayEvaluationPlan,
]:
    blobs_dir = tmp_path / "sealed" / "blobs"
    blobs_dir.mkdir(parents=True, exist_ok=True)
    report_bytes = report_text.encode("utf-8")
    report_sha = hashlib.sha256(report_bytes).hexdigest()
    report_path = blobs_dir / report_sha
    report_path.write_bytes(report_bytes)

    patch_bytes = diff_text.encode("utf-8")
    patch_sha = hashlib.sha256(patch_bytes).hexdigest()
    patch_path = blobs_dir / patch_sha
    patch_path.write_bytes(patch_bytes)

    plan = ReplayEvaluationPlan(
        plan_id="plan-ev-audit",
        scenarios=(
            ScenarioFixture(
                scenario_id="scen-1",
                command="echo ok",
                holdout_labels={"secret_expected_answer": "TOP_SECRET_HOLDOUT_42"},
                seeds=(0,),
            ),
        ),
        metric_name="score",
        unit="pts",
        direction="maximize",
        min_effect=0.5,
    )
    contract = ResearchContract(
        version=1,
        question="Does doubling SCORE improve the verified benchmark?",
        backend="local-sim",
        policy_sha=DIGEST_A,
        budget=ResearchBudget(wall_seconds=60, trials=4, parallelism=1),
        task=FeasibilityTask(
            mode="C",
            baseline_h0="SCORE = 1.0",
            intervention_h1="SCORE = 2.0",
            falsifier="Effect <= 0.0",
            evaluation_plan_sha=plan.compute_seal_sha(),
        ),
    )
    spec = SpecContract(
        id="SPIKE-087",
        slug="audit-check",
        title="Audit check spike",
        kind=SpecKind.SPIKE,
        status=SpecStatus.READY,
        target_branch="main",
        spec_review=True,
        spec_approved=True,
        allowed_paths=["app/algo.py"],
        research=contract,
        body_markdown="## Goal\nCheck 0-Lessons evidence audit.\n",
    )
    request = ResearchRequest(
        project_id="demo",
        spec_id=spec.id,
        run_id="run-001",
        attempt_id="att-001",
        epoch=1,
        spec_sha=DIGEST_B,
        base_oid=BASE_OID,
        input_manifest_sha=DIGEST_C,
        effective_budget=contract.budget,
        contract=contract,
    )
    req_sha = compute_research_request_sha(request)
    bundle = ResearchArtifactBundle(
        request_sha=req_sha,
        journal_sha=DIGEST_C,
        final_seq=1,
        files=(
            ResearchArtifact(
                path=f"blobs/{report_sha}",
                sha256=report_sha,
                size_bytes=len(report_bytes),
                role="report",
            ),
            ResearchArtifact(
                path=f"blobs/{patch_sha}",
                sha256=patch_sha,
                size_bytes=len(patch_bytes),
                role="patch",
            ),
        ),
        trials=(),
        report_sha=report_sha,
        finalist_patch_sha=patch_sha,
    )
    bundle_sha = compute_research_bundle_sha(bundle)
    sealed = SealedArtifactBundle(
        bundle=bundle,
        bundle_sha=bundle_sha,
        store_dir=tmp_path / "sealed",
        files={
            "events.jsonl": SealedFileRecord(
                rel_path="events.jsonl",
                stored_path=tmp_path / "sealed" / "events.jsonl",
                sha256=DIGEST_C,
                size_bytes=0,
            ),
        },
        blob_paths={report_sha: report_path, patch_sha: patch_path},
        events_result=EventsReadResult(
            events=(),
            seq_hashes={},
            highest_seq=1,
            missing_seqs=(),
            has_partial_tail=False,
            bytes_read=0,
        ),
        total_bytes_sealed=len(report_bytes) + len(patch_bytes),
        undeclared_files=(),
    )
    det_verdict = ResearchVerdict(
        bundle_sha=bundle_sha,
        audit_sha=DIGEST_A,
        finding=det_finding,  # type: ignore[arg-type]
        rationale=f"Deterministic replay returned {det_finding}.",
        reusable_patch=reusable_patch if det_finding == "supported" else False,
    )
    det_audit = ResearchAuditResult(
        verdict=det_verdict,
        recommended_gate=NeedsHumanGate.RESEARCH_DECISION_REQUIRED,
        admissible_actions=("PROMOTE", "REWRITE", "DROP", "DEFER")
        if det_finding == "supported"
        else ("DROP", "DEFER"),
        metric_summary=ReplayMetricSummary(
            metric_name="score",
            unit="pts",
            direction="maximize",
            baseline_mean=1.0,
            candidate_mean=2.0,
            effect=1.0,
            ci_low=0.8,
            ci_high=1.2,
            critical_slice_regressions=(),
            falsifiers_triggered=(),
            paired_results=(),
            baseline_invocations=1,
            candidate_invocations=1,
        ),
    )
    return request, spec, sealed, det_audit, plan


def test_large_sealed_blobs_are_redacted_then_bounded(tmp_path: Path) -> None:
    # The PEM footer lies beyond the old 512 KiB read limit.
    label = "RSA PRIVATE KEY"
    secret = f"-----BEGIN {label}-----\n" + "secret\n" * 80000
    payload = secret + f"-----END {label}-----\n" + "observed\n" * 2000
    request, spec, sealed, audit, _ = _make_sample_context(
        tmp_path, report_text="Report\n" + payload, diff_text="+++ b/algo.py\n" + payload
    )
    packet = compile_sealed_evidence_packet(
        request=request, spec=spec, sealed_bundle=sealed, deterministic_audit=audit
    )
    assert packet.bounded_report_excerpt.startswith("Report\n[REDACTED]")
    assert packet.candidate_diff_excerpt.startswith("+++ b/algo.py\n[REDACTED]")
    for excerpt, limit in (
        (packet.bounded_report_excerpt, MAX_EVIDENCE_REPORT_EXCERPT_CHARS),
        (packet.candidate_diff_excerpt, MAX_EVIDENCE_DIFF_EXCERPT_CHARS),
    ):
        assert "secret" not in excerpt
        assert "observed" in excerpt
        assert "[truncated]" in excerpt
        assert len(excerpt) <= limit


def test_zero_lessons_epistemic_isolation_and_secret_redaction_before_truncation(
    tmp_path: Path,
) -> None:
    """Zero `holdout_labels` leak and secrets straddling truncation cutoff redact BEFORE slicing."""
    cutoff = MAX_EVIDENCE_REPORT_EXCERPT_CHARS - 24
    secret_token = "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz1234"
    pem_secret_body = "MIIEOWIBAAKCAQEA9876543210SECRETKEYMATERIALABCDEF"
    pem_header = "-----BEGIN " + "RSA PRIVATE KEY-----"
    pem_footer = "-----END " + "RSA PRIVATE KEY-----"
    pem_block = f"{pem_header}\n{pem_secret_body}\n{pem_footer}\n"
    # Place the Bearer token so it straddles `cutoff` (starts before cutoff, ends after cutoff),
    # and also place a multiline PEM key right before the token so multiline redaction is proven
    # prior to truncation!
    prefix_len = cutoff - len(pem_block) - 20
    secret_report = ("A" * prefix_len) + pem_block + f"Bearer {secret_token}\n" + ("Z" * 100)
    request, spec, sealed, det_audit, plan = _make_sample_context(
        tmp_path,
        report_text=secret_report,
    )

    packet = compile_sealed_evidence_packet(
        request=request,
        spec=spec,
        sealed_bundle=sealed,
        deterministic_audit=det_audit,
        evaluation_plan=plan,
    )
    packet_dump = json.dumps(packet.model_dump(mode="json"))
    assert "TOP_SECRET_HOLDOUT_42" not in packet_dump
    # Prove redaction actually fired on content inside the kept window (not just truncated away!)
    assert "[REDACTED" in packet.bounded_report_excerpt
    assert secret_token not in packet_dump
    assert secret_token[:12] not in packet_dump
    assert secret_token[-12:] not in packet_dump
    assert pem_header not in packet_dump
    assert pem_secret_body[:16] not in packet_dump

    recorder = MockEvidenceSchemaAdapter()
    combined = run_evidence_audit_and_skeptic(
        request=request,
        spec=spec,
        sealed_bundle=sealed,
        deterministic_audit=det_audit,
        auditor_adapter=recorder,
        skeptic_adapter=recorder,
        evaluation_plan=plan,
    )
    assert combined.evidence_audit_complete is True
    assert combined.auditor_report_sha is not None and len(combined.auditor_report_sha) == 64
    assert combined.skeptic_report_sha is not None and len(combined.skeptic_report_sha) == 64
    assert len(recorder.calls) == 2
    assert recorder.calls[0]["role_label"] == "evidence_auditor"
    assert recorder.calls[1]["role_label"] == "evidence_skeptic"
    for call in recorder.calls:
        assert "TOP_SECRET_HOLDOUT_42" not in call["prompt"]
        assert secret_token not in call["prompt"]
        assert secret_token[:12] not in call["prompt"]
        assert pem_secret_body[:16] not in call["prompt"]


def test_workflow_engine_research_lane_never_injects_lessons_into_auditor_or_skeptic(
    tmp_path: Path, temp_repo: Path
) -> None:
    """Real WorkflowEngine + LessonInjector active lesson never enters auditor/skeptic prompts."""
    from tests.unit.test_research_lane_and_closeout import _setup_research_env

    engine, _spec_store, store, paths, _plan, spike = _setup_research_env(tmp_path, temp_repo)
    try:
        lesson_store = FilesystemLessonStore(paths.resolved_lessons_dir())
        canary = Lesson(
            id="LES-001",
            title="CANARY_LESSON_TITLE_999",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.SPIKE, SpecKind.FEAT],
            path_globs=["app/algo.py"],
            cue="CANARY_LESSON_CUE_999",
            guidance="CANARY_LESSON_GUIDANCE_999",
            counterexample="CANARY_LESSON_COUNTER_999",
        )
        lesson_store.save_lesson(canary)

        # Wire a real LessonInjector onto the engine and prove it WOULD match this active lesson
        injector = LessonInjector(lesson_store)
        engine._lesson_provider = injector.select_for_coding
        engine.runtime.lesson_provider = injector.select_for_coding
        matched = engine._lesson_provider(spike)
        assert [item.id for item in matched] == ["LES-001"]

        recorder = MockEvidenceSchemaAdapter()
        engine.research_lane._evidence_auditor_adapter = recorder
        engine.research_lane._evidence_skeptic_adapter = recorder

        runs = engine.tick(spec_id=spike.id)
        assert len(runs) == 1
        assert runs[0].needs_human_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED
        assert len(recorder.calls) == 2
        assert [c["role_label"] for c in recorder.calls] == [
            "evidence_auditor",
            "evidence_skeptic",
        ]
        for call in recorder.calls:
            assert "CANARY_LESSON" not in call["prompt"]
            assert "LES-001" not in call["prompt"]
    finally:
        store.close()


def test_headless_schema_adapter_rejects_orca_and_runs_codex_and_agy_in_isolated_dirs(
    tmp_path: Path,
) -> None:
    """Dedicated schema adapter rejects Orca and executes Codex/Agy in separate fresh temp dirs."""
    with pytest.raises(EvidenceAuditConfigError, match="OrcaAgentRunner"):
        HeadlessEvidenceSchemaAdapter(runner_kind=RunnerKind.ORCA)

    orca_runner = OrcaAgentRunner(orca_config=OrcaConfig(surface="chat"))
    with pytest.raises(EvidenceAuditConfigError, match="OrcaAgentRunner"):
        HeadlessEvidenceSchemaAdapter.from_agent_runner(orca_runner)
    with pytest.raises(EvidenceAuditConfigError, match="OrcaAgentRunner"):
        resolve_evidence_audit_adapters(review_runner=orca_runner)

    # Codex headless schema pass
    codex_invocations: list[dict[str, Any]] = []

    def fake_codex_subproc(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cwd = Path(kwargs["cwd"])
        # Fresh empty temp dir (NOT repo, ZERO specs/lessons/)
        assert cwd.is_dir()
        assert list(cwd.iterdir()) == []
        assert "--skip-git-repo-check" in argv
        assert "--sandbox" in argv and "read-only" in argv
        assert "--output-schema" in argv
        schema_path = Path(argv[argv.index("--output-schema") + 1])
        assert schema_path.is_file()
        codex_invocations.append({"argv": list(argv), "cwd": str(cwd), "stdin": kwargs["input"]})
        if len(codex_invocations) == 1:
            payload = {
                "status": "complete",
                "verdict": "supported",
                "reusable_patch_recommended": True,
                "summary": "Codex auditor confirmed gain.",
                "claim_scope_assessment": "Scoped accurately.",
                "findings": [],
                "incomplete_reason": None,
            }
        else:
            payload = {
                "status": "complete",
                "agrees_with_verdict": True,
                "recommended_downgrade": "none",
                "summary": "Codex skeptic found zero leakage.",
                "challenges": [],
                "incomplete_reason": None,
            }
        stream = "\n".join(
            [
                json.dumps({"type": "turn.started"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"type": "agent_message", "text": json.dumps(payload)},
                    }
                ),
                json.dumps({"type": "turn.completed", "status": "completed"}),
            ]
        )
        return subprocess.CompletedProcess(argv, 0, stdout=stream + "\n", stderr="")

    codex_runner = CodexRunner(codex_bin="codex", runner_fn=fake_codex_subproc)
    codex_adapter = HeadlessEvidenceSchemaAdapter.from_agent_runner(codex_runner)
    request, spec, sealed, det_audit, plan = _make_sample_context(tmp_path)
    combined_codex = run_evidence_audit_and_skeptic(
        request=request,
        spec=spec,
        sealed_bundle=sealed,
        deterministic_audit=det_audit,
        auditor_adapter=codex_adapter,
        evaluation_plan=plan,
    )
    assert combined_codex.evidence_audit_complete is True
    assert len(codex_invocations) == 2
    # Auditor and Skeptic ran in SEPARATE fresh temp directories!
    assert codex_invocations[0]["cwd"] != codex_invocations[1]["cwd"]
    assert combined_codex.verdict.finding == "supported"
    assert combined_codex.verdict.reusable_patch is True

    # Antigravity (agy) headless schema pass
    agy_invocations: list[dict[str, Any]] = []

    def fake_agy_subproc(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cwd = Path(kwargs["cwd"])
        assert cwd.is_dir() and list(cwd.iterdir()) == []
        assert "--print" not in argv
        assert "--disable-slash-commands" in argv
        assert "--print-timeout" in argv
        assert argv[argv.index("--print-timeout") + 1] == "0s"
        assert "--sandbox" in argv
        assert "--json-schema" in argv
        agy_invocations.append({"argv": list(argv), "cwd": str(cwd)})
        if len(agy_invocations) == 1:
            structured: dict[str, Any] = {
                "status": "complete",
                "verdict": "supported",
                "reusable_patch_recommended": True,
                "summary": "Agy auditor confirmed.",
                "claim_scope_assessment": "Valid.",
                "findings": [],
                "incomplete_reason": None,
            }
        else:
            structured = {
                "status": "complete",
                "agrees_with_verdict": True,
                "recommended_downgrade": "none",
                "summary": "Agy skeptic confirmed.",
                "challenges": [],
                "incomplete_reason": None,
            }
        out = (
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "structured_output": structured,
                    },
                }
            )
            + "\n"
        )
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    agy_runner = AntigravityRunner(agy_bin="agy", runner_fn=fake_agy_subproc)
    agy_adapter = HeadlessEvidenceSchemaAdapter.from_agent_runner(agy_runner)
    combined_agy = run_evidence_audit_and_skeptic(
        request=request,
        spec=spec,
        sealed_bundle=sealed,
        deterministic_audit=det_audit,
        auditor_adapter=agy_adapter,
        evaluation_plan=plan,
    )
    assert combined_agy.evidence_audit_complete is True
    assert len(agy_invocations) == 2
    assert agy_invocations[0]["cwd"] != agy_invocations[1]["cwd"]
    # Different auditor/skeptic report digests produce distinct folded audit_sha!
    assert combined_agy.auditor_report_sha != combined_codex.auditor_report_sha
    assert combined_agy.verdict.audit_sha != combined_codex.verdict.audit_sha

    # Non-SUCCESS agy envelope with partial structured_output MUST fail closed!
    def fake_agy_error_subproc(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        out = (
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "ERROR",
                        "error": "upstream refusal",
                        "structured_output": {
                            "status": "complete",
                            "verdict": "supported",
                            "reusable_patch_recommended": True,
                            "summary": "Partial JSON that must NOT be accepted.",
                            "claim_scope_assessment": "Bad.",
                            "findings": [],
                            "incomplete_reason": None,
                        },
                    },
                }
            )
            + "\n"
        )
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    agy_err_adapter = HeadlessEvidenceSchemaAdapter.from_agent_runner(
        AntigravityRunner(agy_bin="agy", runner_fn=fake_agy_error_subproc)
    )
    failed_agy = run_evidence_audit_and_skeptic(
        request=request,
        spec=spec,
        sealed_bundle=sealed,
        deterministic_audit=det_audit,
        auditor_adapter=agy_err_adapter,
        evaluation_plan=plan,
    )
    assert failed_agy.evidence_audit_complete is False
    assert failed_agy.auditor_report_sha is None
    assert failed_agy.skeptic_report_sha is None
    assert failed_agy.verdict.reusable_patch is False
    assert "PROMOTE" not in failed_agy.admissible_actions


@pytest.mark.parametrize("det_veto", ["invalid", "falsified", "inconclusive"])
def test_deterministic_veto_precedence_never_upgraded_by_llm(tmp_path: Path, det_veto: str) -> None:
    """Deterministic invalid/falsified/inconclusive can NEVER be upgraded by LLM passes."""
    request, spec, sealed, det_audit, plan = _make_sample_context(
        tmp_path,
        det_finding=det_veto,
        reusable_patch=False,
    )
    optimistic = MockEvidenceSchemaAdapter(
        auditor_override={
            "status": "complete",
            "verdict": "supported",
            "reusable_patch_recommended": True,
            "summary": "LLM incorrectly tries to upgrade deterministic veto.",
            "claim_scope_assessment": "Looks great.",
            "findings": [],
            "incomplete_reason": None,
        },
        skeptic_override={
            "status": "complete",
            "agrees_with_verdict": True,
            "recommended_downgrade": "none",
            "summary": "Skeptic also agrees.",
            "challenges": [],
            "incomplete_reason": None,
        },
    )
    combined = run_evidence_audit_and_skeptic(
        request=request,
        spec=spec,
        sealed_bundle=sealed,
        deterministic_audit=det_audit,
        auditor_adapter=optimistic,
        evaluation_plan=plan,
    )
    assert combined.verdict.finding == det_veto
    assert combined.verdict.reusable_patch is False
    assert "PROMOTE" not in combined.admissible_actions


def test_skeptic_downgrade_and_incomplete_timeout_block_promote_fail_closed(
    tmp_path: Path,
) -> None:
    """Skeptic leakage downgrade and timed-out/incomplete passes block PROMOTE fail-closed."""
    request, spec, sealed, det_audit, plan = _make_sample_context(tmp_path)

    # 1. Skeptic catches leakage -> downgrades supported -> invalid & blocks PROMOTE
    skeptic_veto = MockEvidenceSchemaAdapter(
        skeptic_override={
            "status": "complete",
            "agrees_with_verdict": False,
            "recommended_downgrade": "invalid",
            "summary": "Leakage found in candidate diff.",
            "challenges": [
                {
                    "category": "leakage",
                    "severity": "blocker",
                    "title": "Test split leakage",
                    "detail": "Candidate hardcoded holdout constant.",
                    "sustained": True,
                }
            ],
            "incomplete_reason": None,
        }
    )
    downgraded = run_evidence_audit_and_skeptic(
        request=request,
        spec=spec,
        sealed_bundle=sealed,
        deterministic_audit=det_audit,
        auditor_adapter=skeptic_veto,
        evaluation_plan=plan,
    )
    assert downgraded.verdict.finding == "invalid"
    assert downgraded.verdict.reusable_patch is False
    assert downgraded.admissible_actions == ("DROP", "DEFER")

    # 2. Timed-out skeptic pass marks audit incomplete & blocks PROMOTE fail-closed
    timeout_pat = "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz1234"

    class _TimeoutSkeptic:
        def run_schema_pass(self, **kwargs: Any) -> dict[str, Any]:
            if kwargs["role_label"] == "evidence_skeptic":
                raise RunnerTimeoutError(
                    f"skeptic timed out with token {timeout_pat}",
                    timeout_sec=10,
                    elapsed_ms=10000,
                    partial_output="",
                )
            return {
                "status": "complete",
                "verdict": "supported",
                "reusable_patch_recommended": True,
                "summary": "Auditor passed.",
                "claim_scope_assessment": "OK.",
                "findings": [],
                "incomplete_reason": None,
            }

    timed_out = run_evidence_audit_and_skeptic(
        request=request,
        spec=spec,
        sealed_bundle=sealed,
        deterministic_audit=det_audit,
        auditor_adapter=_TimeoutSkeptic(),
        evaluation_plan=plan,
    )
    assert timed_out.evidence_audit_complete is False
    assert timed_out.auditor_report_sha is not None
    assert timed_out.skeptic_report_sha is None
    assert timed_out.verdict.reusable_patch is False
    assert "PROMOTE" not in timed_out.admissible_actions
    assert timeout_pat not in timed_out.verdict.rationale
    assert timed_out.incomplete_reasons


@pytest.mark.parametrize("stage", ["collecting", "auditing"])
def test_legacy_live_reaudit_failure_preserves_closeout(
    tmp_path: Path, temp_repo: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    from tests.unit.test_research_lane_and_closeout import _setup_research_env

    engine, _, store, _, _, spec = _setup_research_env(tmp_path, temp_repo)
    with store:
        lane = engine.research_lane
        run = lane.execute_research_spec(spec)
        att = store.get_active_research_attempt("demo", spec.id)
        assert att is not None and att.audit_sha
        legacy = {
            "finding": "supported",
            "reusable_patch": True,
            "admissible_actions": ["PROMOTE", "REWRITE", "DROP", "DEFER"],
        }
        store._conn.execute(
            "UPDATE research_attempts SET verdict_json = ? WHERE attempt_id = ?",
            (json.dumps(legacy), att.attempt_id),
        )
        store._conn.commit()
        failures = []

        def fail(*args: Any, **kwargs: Any) -> None:
            failures.append(store.get_research_attempt(att.attempt_id).substate)
            if stage == "collecting":
                raise OSError("collection unavailable")
            raise EvidenceAuditConfigError("auditor unavailable")

        if stage == "collecting":
            monkeypatch.setattr(lane._resolve_backend(att.backend), "collect_sealed", fail)
        else:
            monkeypatch.setattr(
                "forgecruise.engine.research_lane.resolve_evidence_audit_adapters", fail
            )

        engine.reconcile_interrupted_runs()
        assert failures == [stage]
        recovered = store.get_research_attempt(att.attempt_id)
        assert recovered is not None and recovered.substate == "awaiting_decision"
        assert recovered.audit_sha == att.audit_sha
        assert recovered.auditor_report_sha is None and recovered.skeptic_report_sha is None
        verdict = json.loads(recovered.verdict_json or "{}")
        assert verdict["evidence_audit_complete"] is False
        assert verdict["reusable_patch"] is False
        assert verdict["admissible_actions"] == ["REWRITE", "DROP", "DEFER"]
        assert lane.preview(spec.id, action="drop").action == "DROP"
        assert all(r.id != run.id for r in engine.reconcile_interrupted_runs())
        assert failures == [stage]


def test_reconciler_recovered_exit_and_pre_feat_087_pending_route_through_0_lessons_audit(
    tmp_path: Path, temp_repo: Path
) -> None:
    """Recovered exited attempts & pre-FEAT-087 pending attempts run identical 0-Lessons audit."""
    from tests.unit.test_research_lane_and_closeout import _setup_research_env

    # 1. Recovered exited attempt after daemon restart
    engine, _spec_store, store, _paths, _plan, spec = _setup_research_env(tmp_path, temp_repo)
    try:
        # Claim, stage, launch, wait for job to exit without calling _collect_and_audit
        claimed = engine.research_lane.claim_research_spec(spec)
        assert claimed is not None
        run, _ = claimed
        att = store.get_active_research_attempt("demo", spec.id)
        assert att is not None
        eval_plan = engine.research_lane._resolve_evaluation_plan(spec)
        split = engine.research_lane._allocator(att).plan_budget(
            spec.research.budget,  # type: ignore[union-attr]
            replay_pairs=1,
        )
        req, staged, req_sha = engine.research_lane._build_and_stage_request(
            spec,
            att,
            search_budget=split.search_budget,
            evaluation_plan=eval_plan,
        )
        backend = engine.research_lane._resolve_backend("local-sim", for_dispatch=True)
        backend.register_exchange(att.attempt_id, staged)
        job = backend.ensure_started(req)
        # Wait for worker subprocess to finish cleanly
        for _ in range(200):
            job = backend.status(job.job_handle)
            if job.state == "succeeded":
                break
            import time

            time.sleep(0.05)
        assert job.state == "succeeded"
        # Persist executing state as if daemon crashed right before collection/audit
        refreshed = store.get_research_attempt(att.attempt_id)
        assert refreshed is not None
        store.update_research_attempt(
            refreshed.attempt_id,
            refreshed.epoch,
            lease_generation=refreshed.lease_generation,
            substate="executing",
            job_handle=job.job_handle,
            expected_substates=("launching", "executing"),
        )
        # Clear in-memory caches so reconciler reconstructs strictly from disk!
        engine.research_lane._requests_by_attempt.clear()
        engine.research_lane._exchanges_by_attempt.clear()

        auditor_spy = MockEvidenceSchemaAdapter()
        engine.research_lane._evidence_auditor_adapter = auditor_spy
        engine.research_lane._evidence_skeptic_adapter = auditor_spy

        recovered = engine.reconcile_interrupted_runs()
        assert any(
            r.id == run.id and r.needs_human_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED
            for r in recovered
        )
        final_att = store.get_research_attempt(att.attempt_id)
        assert final_att is not None
        assert final_att.substate == "awaiting_decision"
        assert final_att.auditor_report_sha is not None
        assert final_att.skeptic_report_sha is not None
        assert len(auditor_spy.calls) == 2

        # 2. Simulate genuine pre-FEAT-087 pending attempt ALREADY paused at
        # NEEDS_HUMAN / RESEARCH_DECISION_REQUIRED (no `evidence_audit_complete` key) ->
        # reconciler MUST still route it through the 0-Lessons audit pipeline!
        store._conn.execute(
            """
            UPDATE research_attempts
            SET auditor_report_sha = NULL,
                skeptic_report_sha = NULL,
                verdict_json = ?
            WHERE attempt_id = ?
            """,
            (
                json.dumps(
                    {
                        "finding": "supported",
                        "reusable_patch": True,
                        "rationale": "Legacy pre-FEAT-087 deterministic audit only",
                        "admissible_actions": ["PROMOTE", "REWRITE", "DROP", "DEFER"],
                    }
                ),
                att.attempt_id,
            ),
        )
        store._conn.commit()
        auditor_spy.calls.clear()

        recovered_legacy = engine.reconcile_interrupted_runs()
        assert any(
            r.id == run.id and r.needs_human_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED
            for r in recovered_legacy
        )
        post_legacy_att = store.get_research_attempt(att.attempt_id)
        assert post_legacy_att is not None
        assert post_legacy_att.auditor_report_sha is not None
        assert post_legacy_att.skeptic_report_sha is not None
        assert len(auditor_spy.calls) == 2
        assert json.loads(post_legacy_att.verdict_json or "{}")["evidence_audit_complete"] is True

        # 3. Pre-FEAT-087 already-paused attempt with EXPIRED deadline and stale non-null
        # auditor_report_sha: MUST strip PROMOTE/reusable_patch fail-closed, overwrite stale
        # SHAs to None (no COALESCE retention!), preserve REWRITE/DROP/DEFER without clobbering
        # into infra_aborted, and NOT re-audit in a loop on subsequent reconciler passes!
        store._conn.execute(
            """
            UPDATE research_attempts
            SET deadline_at = '2020-01-01T00:00:00Z',
                auditor_report_sha = ?,
                skeptic_report_sha = ?,
                verdict_json = ?
            WHERE attempt_id = ?
            """,
            (
                DIGEST_A,
                DIGEST_B,
                json.dumps(
                    {
                        "finding": "supported",
                        "reusable_patch": True,
                        "rationale": "Expired legacy pre-FEAT-087 attempt",
                        "admissible_actions": ["PROMOTE", "REWRITE", "DROP", "DEFER"],
                    }
                ),
                att.attempt_id,
            ),
        )
        store._conn.commit()
        auditor_spy.calls.clear()

        recovered_expired = engine.reconcile_interrupted_runs()
        assert any(
            r.id == run.id
            and r.phase == RunPhase.NEEDS_HUMAN
            and r.needs_human_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED
            for r in recovered_expired
        )
        assert len(auditor_spy.calls) == 0
        post_expired_att = store.get_research_attempt(att.attempt_id)
        assert post_expired_att is not None
        assert post_expired_att.substate == "awaiting_decision"
        assert post_expired_att.auditor_report_sha is None
        assert post_expired_att.skeptic_report_sha is None
        expired_verdict = json.loads(post_expired_att.verdict_json or "{}")
        assert expired_verdict["evidence_audit_complete"] is False
        assert expired_verdict["reusable_patch"] is False
        assert "PROMOTE" not in expired_verdict["admissible_actions"]
        assert expired_verdict["admissible_actions"] == ["REWRITE", "DROP", "DEFER"]

        # Second reconciler pass MUST be a no-op (no re-audit loop on already-marked row!)
        second_pass = engine.reconcile_interrupted_runs()
        assert all(r.id != run.id for r in second_pass)
        assert len(auditor_spy.calls) == 0
    finally:
        store.close()


def test_skeptic_requires_explicit_decision_and_shares_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, spec, sealed, audit, plan = _make_sample_context(tmp_path)
    runner = MockEvidenceSchemaAdapter(skeptic_override={"summary": "Looks good"})

    def review():
        return run_evidence_audit_and_skeptic(
            request=request,
            spec=spec,
            sealed_bundle=sealed,
            deterministic_audit=audit,
            evaluation_plan=plan,
            auditor_adapter=runner,
            timeout_sec=10,
        )

    result = review()
    assert not result.evidence_audit_complete
    assert "PROMOTE" not in result.admissible_actions

    from forgecruise.runners.mock import MockRunner

    with pytest.raises(EvidenceAuditConfigError):
        HeadlessEvidenceSchemaAdapter.from_agent_runner(MockRunner())
    runner = MockEvidenceSchemaAdapter(
        auditor_override={
            "summary": "Looks good",
            "verdict": "supported",
            "reusable_patch_recommended": True,
        }
    )
    assert "PROMOTE" not in review().admissible_actions
    runner = MockEvidenceSchemaAdapter(
        auditor_override={
            "status": "complete",
            "summary": "Framing only",
            "verdict": "framed",
            "reusable_patch_recommended": True,
        }
    )
    assert "PROMOTE" not in review().admissible_actions
    runner = MockEvidenceSchemaAdapter()
    clock = [0.0]
    timeouts = []
    original = runner.run_schema_pass

    def delayed(**kwargs):
        timeouts.append(kwargs["timeout_sec"])
        clock[0] += 7
        return original(**kwargs)

    monkeypatch.setattr("forgecruise.research.evidence_auditor.time.monotonic", lambda: clock[0])
    monkeypatch.setattr(runner, "run_schema_pass", delayed)
    late = review()
    assert timeouts == [10, 3]
    assert not late.evidence_audit_complete
    assert "PROMOTE" not in late.admissible_actions
