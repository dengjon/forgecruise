"""Unit & lifecycle tests for ResearchLaneCoordinator, reconciler, and closeout (FEAT-085)."""

from __future__ import annotations

import json
import stat
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from forgecruise.config import (
    ApprovalPolicyConfig,
    ControlPolicyConfig,
    HandoffMode,
    ProjectConfig,
    ResearchBackendBinding,
    ResearchIsolationMode,
    ResearchPolicyConfig,
    VerifyExecutorConfig,
    VerifyExecutorMode,
    load_config,
    save_config,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.engine._controls import run_convert_spec
from forgecruise.engine.research_lane import ResearchPathsContext
from forgecruise.handoff import GitStateChannel
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    HandoffStage,
    HandoffState,
    NeedsHumanGate,
    PullRequestInfo,
    RunPhase,
    SpecContract,
    SpecKind,
    SpecStatus,
    compute_spec_sha,
)
from forgecruise.ports import ResearchLookupUncertainError
from forgecruise.research.audit import ReplayEvaluationPlan, ScenarioFixture
from forgecruise.research.budget import ResearchBudgetAllocator
from forgecruise.research.closeout import (
    ResearchCloseoutError,
    ResearchDecisionConflictError,
    recover_pending_research_outbox,
)
from forgecruise.research.evidence_auditor import MockEvidenceSchemaAdapter
from forgecruise.research.models import (
    ExperimentTrial,
    FeasibilityTask,
    ResearchArtifactBundle,
    ResearchBudget,
    ResearchContract,
    ResearchJob,
    ResearchProgress,
    ResearchRequest,
    compute_research_policy_sha,
    compute_research_request_sha,
)
from forgecruise.runners.mock import MockRunner
from forgecruise.specs import FilesystemSpecStore, SpecValidationError
from forgecruise.store import RuntimeStore
from forgecruise.verify_executors import HostVerifyExecutor
from forgecruise.workspace import GitWorktreeSandbox

DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
DIGEST_C = "c" * 64


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _write_type_c_worker_script(script_path: Path, *, mode: str = "succeed") -> Path:
    """Create a tiny deterministic local Type C research backend executable."""
    script_body = f"""#!/usr/bin/env python3
import hashlib, json, os, sys
from pathlib import Path

in_dir = Path(os.environ["FORGECRUISE_RESEARCH_IN_DIR"])
out_dir = Path(os.environ["FORGECRUISE_RESEARCH_OUT_DIR"])
req = json.loads((in_dir / "request.json").read_text(encoding="utf-8"))
req_sha = os.environ["FORGECRUISE_RESEARCH_REQUEST_SHA"]

mode = {mode!r}
if mode == "fail":
    sys.stderr.write("simulated backend infra failure\\n")
    sys.exit(2)

out_dir.mkdir(parents=True, exist_ok=True)
blobs_dir = out_dir / "blobs"
blobs_dir.mkdir(parents=True, exist_ok=True)

report_bytes = b"# Feasibility Report\\nCandidate improved latency cleanly.\\n"
report_sha = hashlib.sha256(report_bytes).hexdigest()
(blobs_dir / "report.md").write_bytes(report_bytes)

# Build a clean unified diff patch touching app/algo.py (allowed_paths)
patch_text = (
    "diff --git a/app/algo.py b/app/algo.py\\n"
    "--- a/app/algo.py\\n"
    "+++ b/app/algo.py\\n"
    "@@ -1 +1 @@\\n"
    "-SCORE = 1.0\\n"
    "+SCORE = 2.0\\n"
)
patch_bytes = patch_text.encode("utf-8")
patch_sha = hashlib.sha256(patch_bytes).hexdigest()
(blobs_dir / "finalist.patch").write_bytes(patch_bytes)

trial = {{
    "trial_id": "trial-1",
    "seq": 1,
    "state": "completed",
    "scenario_ids": ["scen-1"],
    "claimed_score": 2.0,
    "evidence_digests": [report_sha],
}}
events_bytes = (json.dumps(trial, sort_keys=True, separators=(",", ":")) + "\\n").encode("utf-8")
journal_sha = hashlib.sha256(events_bytes).hexdigest()
(out_dir / "events.jsonl").write_bytes(events_bytes)

bundle = {{
    "request_sha": req_sha,
    "journal_sha": journal_sha,
    "final_seq": 1,
    "files": [
        {{
            "path": "blobs/report.md",
            "sha256": report_sha,
            "size_bytes": len(report_bytes),
            "media_type": "text/markdown",
            "role": "report",
        }},
        {{
            "path": "blobs/finalist.patch",
            "sha256": patch_sha,
            "size_bytes": len(patch_bytes),
            "media_type": "text/x-diff",
            "role": "patch",
        }},
    ],
    "trials": [trial],
    "report_sha": report_sha,
    "finalist_patch_sha": patch_sha,
}}
(out_dir / "bundle.json").write_text(json.dumps(bundle, sort_keys=True), encoding="utf-8")
"""
    script_path.parent.mkdir(parents=True, exist_ok=True)
    script_path.write_text(script_body, encoding="utf-8")
    script_path.chmod(script_path.stat().st_mode | stat.S_IXUSR | stat.S_IRUSR)
    return script_path


def _setup_research_env(
    tmp_path: Path,
    temp_repo: Path,
    *,
    worker_mode: str = "succeed",
    handoff_mode: HandoffMode = HandoffMode.NONE,
    control_policy: ControlPolicyConfig | None = None,
    approval_policy: ApprovalPolicyConfig | None = None,
    extra_backends: dict[str, Any] | None = None,
) -> tuple[
    WorkflowEngine,
    FilesystemSpecStore,
    RuntimeStore,
    ResearchPathsContext,
    ReplayEvaluationPlan,
    SpecContract,
]:
    # Ensure app/algo.py exists in target repo on main
    algo_file = temp_repo / "app" / "algo.py"
    algo_file.parent.mkdir(parents=True, exist_ok=True)
    algo_file.write_text("SCORE = 1.0\n", encoding="utf-8")
    _git(temp_repo, "add", "app/algo.py")
    _git(temp_repo, "commit", "-m", "chore: seed baseline algo.py")

    worker_exe = _write_type_c_worker_script(tmp_path / "run_research.py", mode=worker_mode)
    ext_docs_root = tmp_path / "control-docs"
    exp_dir = ext_docs_root / "docs" / "experiments"
    adr_dir = ext_docs_root / "docs" / "adr"
    exp_dir.mkdir(parents=True, exist_ok=True)
    adr_dir.mkdir(parents=True, exist_ok=True)

    binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
        executable=str(worker_exe),
    )
    policy = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["local-sim"],
        max_budget=ResearchBudget(
            wall_seconds=120,
            cpu_seconds=120,
            trials=20,
            parallelism=2,
            output_bytes=16 * 1024 * 1024,
        ),
        require_isolated_for_untrusted=False,
        experiments_docs_root=str(ext_docs_root),
        backend_bindings={"local-sim": binding},
    )
    cfg = load_config(temp_repo).model_copy(
        update={
            "research_policy": policy,
            "handoff_mode": handoff_mode,
            "control_policy": control_policy or ControlPolicyConfig(),
            "approval_policy": approval_policy or ApprovalPolicyConfig(),
        }
    )
    save_config(temp_repo, cfg)
    # Reload won't have local-only fields from tracked config, so keep `cfg` in memory.

    plan = ReplayEvaluationPlan(
        plan_id="plan-type-c",
        scenarios=(
            ScenarioFixture(
                scenario_id="scen-1",
                command=(
                    'python3 -c "import json, pathlib; '
                    "ns={}; exec(pathlib.Path('app/algo.py').read_text(), ns); "
                    "print(json.dumps({'value': float(ns['SCORE'])}))\""
                ),
                seeds=(0,),
            ),
        ),
        metric_name="score",
        unit="pts",
        direction="maximize",
        min_effect=0.5,
    )
    policy_sha = compute_research_policy_sha(backend="local-sim", policy=policy)
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec = SpecContract(
        id="SPIKE-001",
        slug="algo-speedup",
        title="Test algo speedup feasibility",
        kind=SpecKind.SPIKE,
        status=SpecStatus.READY,
        target_branch="main",
        spec_review=True,
        spec_approved=True,
        allowed_paths=["app/algo.py"],
        research=ResearchContract(
            version=1,
            question="Does doubling SCORE pass paired confirmation replay?",
            backend="local-sim",
            policy_sha=policy_sha,
            budget=ResearchBudget(
                wall_seconds=60,
                trials=8,
                parallelism=1,
                output_bytes=4 * 1024 * 1024,
            ),
            task=FeasibilityTask(
                mode="C",
                baseline_h0="SCORE remains 1.0",
                intervention_h1="SCORE improves to 2.0",
                falsifier="Effect <= 0.0",
                evaluation_plan_sha=plan.compute_seal_sha(),
            ),
        ),
        body_markdown="## Goal\nEvaluate Type C feasibility cleanly.\n",
    )
    spec_store.save_spec(spec)

    state_dir = temp_repo / ".forgecruise" / "state"
    store = RuntimeStore(state_dir / "runtime.db")
    paths = ResearchPathsContext(
        specs_root=spec_store.specs_root,
        state_dir=state_dir,
        experiments_docs_dir=exp_dir,
        adr_docs_dir=adr_dir,
    )
    verify_exec = HostVerifyExecutor(VerifyExecutorConfig(mode=VerifyExecutorMode.HOST))
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=cfg.protected_paths,
        boundary_policy=cfg.boundary_policy,
        worktrees_root=state_dir / "worktrees",
        state_dir=state_dir,
        verify_executor=verify_exec,
    )
    host = LocalGitAdapter(temp_repo, store)
    handoff_channel = (
        GitStateChannel(temp_repo, single_repo=True)
        if handoff_mode == HandoffMode.GIT_STATE
        else None
    )
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=MockRunner(),
        evidence_auditor_adapter=MockEvidenceSchemaAdapter(),
        host=host,
        handoff_channel=handoff_channel,
        project_id="demo",
        research_paths=paths,
        backends=extra_backends,
        evaluation_plans={spec.id: plan},
        verify_executor=verify_exec,
    )
    return engine, spec_store, store, paths, plan, spec


# ---------------------------------------------------------------------------
# 1. Mandatory Named Test: Zero PRs & All Alternate Control Guards
# ---------------------------------------------------------------------------


def test_research_spike_zero_pr_and_alternate_control_guards(
    tmp_path: Path, temp_repo: Path
) -> None:
    """Research SPIKE executes locally -> Gate #5 with zero PRs and blocks all alternate paths."""
    engine, spec_store, store, _paths, _plan, spec = _setup_research_env(
        tmp_path, temp_repo, handoff_mode=HandoffMode.GIT_STATE
    )
    try:
        assert spec.research is not None
        unmetered = spec.research.model_copy(
            update={"budget": spec.research.budget.model_copy(update={"cpu_seconds": 60})}
        )
        assert engine.claim_spec_run(spec.model_copy(update={"research": unmetered})) is None
        assert store.get_latest_research_attempt(spec.id) is None

        # Honor FEAT-079 `hold` before launching
        store.apply_spec_hold(
            spec_id=spec.id, held=True, reason="maintenance freeze", actor="alice"
        )
        assert engine.inspect_pending_work(spec_id=spec.id) == []
        assert engine.claim_spec_run(spec) is None
        with pytest.raises(ValueError, match="held"):
            engine.execute_spec(spec)
        store.apply_spec_hold(spec_id=spec.id, held=False, reason=None, actor="alice")

        # Execute end-to-end Type C via tick() -> Gate #5 RESEARCH_DECISION_REQUIRED
        runs = engine.tick(spec_id=spec.id)
        assert len(runs) == 1
        run = runs[0]
        assert run.phase == RunPhase.NEEDS_HUMAN
        assert run.needs_human_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED
        assert run.pr_number is None
        assert engine.host.list_open_pull_requests() == []

        # Verified events emitted: research.trial_recorded & research.audited
        ev_types = [e.event_type for e in store.list_events()]
        assert "research.trial_recorded" in ev_types
        assert "research.audited" in ev_types

        # ZERO generic fc/state envelopes published
        assert engine.handoff_channel is not None
        assert engine.handoff_channel.get_envelope("demo", spec.id, pull_first=False) is None
        with pytest.raises(ValueError, match="research-managed"):
            engine.runtime.publish_handoff_state(
                spec=spec,
                run=run,
                stage=HandoffStage.DISPATCH,
                state=HandoffState.RUNNING,
            )

        # Block ALL alternate control paths (YAML + durable research_attempts)
        with pytest.raises(ValueError, match="research-managed"):
            engine.handoff_worktree(spec, temp_repo)
        with pytest.raises(SpecValidationError, match="research-enabled"):
            spec_store.prepare_conversion(spec.id, to_kind=SpecKind.FEAT)
        with pytest.raises(SpecValidationError, match="research-enabled"):
            run_convert_spec(
                spec_store=spec_store,
                store=store,
                config=engine.config,
                spec_id=spec.id,
                to_kind=SpecKind.FEAT,
            )
        with pytest.raises(SpecValidationError, match="research-enabled"):
            spec_store.retarget_specs([spec.id], target_branch="feat/other")
        with pytest.raises(ValueError, match="retry"):
            engine.retry_spec(spec.id)
        with pytest.raises(ValueError, match="forgecruise research cancel"):
            engine.abort_spec(spec.id)
        with pytest.raises(ValueError, match="boundary"):
            engine.request_boundary_approval(spec.id, expected_sha="a" * 40)
        with pytest.raises(ValueError, match="approve PR"):
            engine.approve_pr(spec.id)

        # MergeQueue.land refuses research-managed Spec fail-closed
        fake_pr = PullRequestInfo(
            number=99,
            url="https://local/pr/99",
            branch_name=run.branch_name,
            target_branch="main",
            head_sha="a" * 40,
        )
        with pytest.raises(ValueError, match="research-managed"):
            engine.merge_queue.land(spec, run, fake_pr)

        # Even with YAML `research` stripped, durable `research_attempts` still blocks controls!
        stripped = spec.model_copy(update={"research": None})
        spec_store.save_spec(stripped)
        with pytest.raises(ValueError, match="durable research attempts"):
            run_convert_spec(
                spec_store=spec_store,
                store=store,
                config=engine.config,
                spec_id=spec.id,
                to_kind=SpecKind.FEAT,
            )
        with pytest.raises(ValueError, match="durable research attempts"):
            engine.retry_spec(spec.id)
        from forgecruise.engine._stages import dispatch_claimed_spec
        from forgecruise.engine.planner import RESUME_AFTER_BOUNDARY_APPROVAL, WorkPlan

        wrong_branch = fake_pr.model_copy(update={"branch_name": "wrong"})
        with pytest.raises(ValueError, match="research-managed"):
            engine.merge_queue.land(stripped, run, wrong_branch)
        with pytest.raises(ValueError, match="research-managed"):
            engine.promotion.resume_promotion_after_boundary_approval(stripped, run)
        with pytest.raises(ValueError, match="research-managed"):
            engine.convergence.run_convergent_review(spec=stripped)
        with pytest.raises(ValueError, match="research-managed"):
            dispatch_claimed_spec(
                engine,
                stripped,
                run,
                plan=WorkPlan(
                    spec=stripped,
                    stage=run.stage,
                    action=RESUME_AFTER_BOUNDARY_APPROVAL,
                    reason="stale",
                ),
            )
        assert store.get_run(run.id) == run
        # Restore original contract
        spec_store.save_spec(spec)

        # Legacy non-research SPIKE still works untouched!
        legacy_spike = spec_store.create_spec(
            kind=SpecKind.SPIKE,
            slug="legacy-spike",
            title="Legacy non-research spike",
            target_branch="main",
            allowed_paths=["app/"],
            spec_review=False,
        )
        spec_store.mark_ready(legacy_spike.id)
        legacy_runs = engine.tick(spec_id=legacy_spike.id)
        assert len(legacy_runs) == 1
        assert legacy_runs[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert legacy_runs[0].pr_number is not None
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Mandatory Named Test: Crash-Idempotent Outbox & Single Spec Materialization
# ---------------------------------------------------------------------------


def test_research_outbox_crash_recovery_idempotent_single_spec(
    tmp_path: Path, temp_repo: Path
) -> None:
    """Crash after outbox commit recovers idempotently with companion-first order."""
    engine, spec_store, store, paths, _plan, spec = _setup_research_env(tmp_path, temp_repo)
    try:
        runs = engine.tick(spec_id=spec.id)
        assert runs[0].needs_human_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED

        # 1. Strictly non-mutating preview (no decision_sha or revision required!)
        pinned_dt = datetime(2026, 12, 31, 23, 59, 0, tzinfo=UTC)
        preview = engine.research_lane.preview(
            spec.id,
            action="rewrite",
            target_kind=SpecKind.FEAT,
            reason="Verified 2x speedup; rewrite cleanly",
            include_adr=True,
            now_utc=pinned_dt,
        )
        assert preview.action == "REWRITE"
        assert preview.active_revision == 0
        assert preview.reserved_spec_id == "FEAT-001"
        assert preview.pinned_date == "2026-12"
        assert [eff["effect_key"] for eff in preview.outbox_effects] == [
            "01_experiment_report",
            "02_adr_doc",
            "99_spec_proposal",
        ]
        # Preview wrote ZERO files
        assert list(paths.experiments_docs_dir.iterdir()) == []
        assert list(paths.adr_docs_dir.iterdir()) == []

        # 2. Simulate crash right AFTER atomic DB commit of decision + outbox (zero files on disk)
        attempt = store.get_latest_research_attempt(spec.id, project_id="demo")
        assert attempt is not None
        dec_row, outbox_rows, created = store.commit_research_decision(
            attempt_id=attempt.attempt_id,
            epoch=attempt.epoch,
            expected_revision=preview.active_revision,
            decision_sha=preview.decision_sha,
            action=preview.action,
            target_kind=preview.target_kind,
            actor="alice",
            reason=preview.reason,
            verdict_json=preview.verdict_json,
            rendered_digests=preview.rendered_digests,
            outbox_rows=preview.outbox_effects,
            project_id="demo",
            spec_id=spec.id,
            run_id=attempt.run_id,
            owner=spec.owner,
        )
        assert created is True
        assert dec_row["status"] == "pending"
        assert len(outbox_rows) == 3
        with pytest.raises(ValueError, match="epoch"):
            store.finalize_terminal_research_close_in_store(
                attempt_id=attempt.attempt_id,
                epoch=attempt.epoch + 1,
                run_id=attempt.run_id,
                decision_sha=preview.decision_sha,
                action=preview.action,
                project_id="demo",
                spec_id=spec.id,
                owner=None,
                revision=1,
                actor="alice",
                reason="stale epoch",
            )
        assert store.list_research_decisions()[0]["status"] == "pending"
        assert store.get_run(attempt.run_id).phase == RunPhase.NEEDS_HUMAN

        # Conflicting second decision from a SECOND awaiting attempt on the SAME target
        # MUST fail closed specifically via SQLite unique index (`sqlite3.IntegrityError`)!
        import sqlite3

        spike2 = spec_store.save_spec(
            spec_store.create_spec(
                kind=SpecKind.SPIKE,
                slug="conflict-spike",
                title="Conflict Spike",
                target_branch="main",
                allowed_paths=["app/algo.py"],
            ).model_copy(update={"research": spec.research, "spec_review": True})
        )
        claimed2 = store.claim_research_attempt(
            project_id="demo",
            spec_id=spike2.id,
            spec_sha=compute_spec_sha(spike2),
            base_oid=attempt.base_oid,
            policy_sha=attempt.policy_sha,
            backend=attempt.backend,
            budget=ResearchBudget(wall_seconds=60, trials=6, parallelism=1),
            branch_name="fc/research-SPIKE-002",
            target_branch="main",
        )
        assert claimed2 is not None
        _run2, att2 = claimed2
        store.update_research_attempt(att2.attempt_id, att2.epoch, substate="awaiting_decision")
        with pytest.raises(sqlite3.IntegrityError):
            store.commit_research_decision(
                attempt_id=att2.attempt_id,
                epoch=att2.epoch,
                expected_revision=0,
                decision_sha="f" * 64,
                action="DROP",
                target_kind=None,
                actor="bob",
                reason="conflict on same canonical_target",
                verdict_json=preview.verdict_json,
                rendered_digests=preview.rendered_digests,
                outbox_rows=preview.outbox_effects[:1],
                project_id="demo",
                spec_id=spike2.id,
                run_id=att2.run_id,
                owner=spike2.owner,
            )
        # Clean up conflict probe attempt so recovery only inspects SPIKE-001
        store.cancel_research_attempt_in_store(
            attempt_id=att2.attempt_id,
            epoch=att2.epoch,
            project_id="demo",
            spec_id=spike2.id,
            owner=spike2.owner,
            actor="ops",
            reason="cleanup probe",
        )

        # Simulate partial write before crash: companion experiment report written, spec.md missing!
        exp_path = paths.experiments_docs_dir / "2026-12-SPIKE-001-algo-speedup.md"
        exp_content = preview.rendered_files[str(exp_path.resolve(strict=False))]
        exp_path.write_text(exp_content, encoding="utf-8")

        # Run startup recovery even while run is at NEEDS_HUMAN (and across month rollover!)
        recovered = engine.reconcile_interrupted_runs()
        assert any(
            r.id == attempt.run_id and r.phase == RunPhase.RESEARCH_CLOSED for r in recovered
        )

        # Companion report + ADR + exactly ONE follow-up review_required Spec exist
        assert exp_path.is_file()
        assert "2026-12" in exp_path.name
        adr_files = list(paths.adr_docs_dir.glob("0001-*.md"))
        assert len(adr_files) == 1
        created_spec = spec_store.get_spec("FEAT-001")
        assert created_spec.status == SpecStatus.REVIEW_REQUIRED
        assert created_spec.spec_approved is False
        assert created_spec.provenance_from == "SPIKE-001"
        assert created_spec.seed_binding is None

        # SPIKE-001 archived as CLOSED (NEVER MERGED)
        archived_spike = spec_store.get_spec("SPIKE-001")
        assert archived_spike.archived is True
        assert archived_spike.status == SpecStatus.CLOSED

        # Re-running decide with same decision_sha is crash-idempotent and creates ZERO duplicates
        replay_res = engine.research_lane.decide(
            spec.id,
            action="rewrite",
            expected_revision=0,
            expected_decision_sha=preview.decision_sha,
            target_kind=SpecKind.FEAT,
            reason="Verified 2x speedup; rewrite cleanly",
            include_adr=True,
            actor="alice",
        )
        assert replay_res.created_spec_id == "FEAT-001"
        assert (
            len(
                [
                    s
                    for s in spec_store.list_specs(include_archived=True)
                    if s.id.startswith("FEAT-")
                ]
            )
            == 1
        )

        # Replay decide AFTER follow-up FEAT-001 is legitimately approved (mutating spec.md)
        # MUST still succeed idempotently without failing on post-creation edits!
        spec_store.approve_spec("FEAT-001")
        replay_after_edit = engine.research_lane.decide(
            spec.id,
            action="rewrite",
            target_kind=SpecKind.FEAT,
            expected_revision=0,
            expected_decision_sha=preview.decision_sha,
            reason="Verified 2x speedup; rewrite cleanly",
            actor="alice",
            include_adr=True,
            now_utc=datetime(2027, 1, 15, 0, 0, 0, tzinfo=UTC),
        )
        assert replay_after_edit.status == "applied"
        assert replay_after_edit.created_spec_id == "FEAT-001"
        assert replay_after_edit.run_phase == RunPhase.RESEARCH_CLOSED.value
        # Replay with mismatched action/revision/missing --to on PROMOTE MUST fail closed!
        with pytest.raises(ResearchCloseoutError, match="--to"):
            engine.research_lane.decide(
                spec.id,
                action="promote",
                expected_revision=0,
                expected_decision_sha=preview.decision_sha,
                actor="alice",
            )
        with pytest.raises(ResearchDecisionConflictError):
            engine.research_lane.decide(
                spec.id,
                action="promote",
                target_kind=SpecKind.FEAT,
                expected_revision=0,
                expected_decision_sha=preview.decision_sha,
                actor="alice",
            )
        with pytest.raises(ResearchDecisionConflictError):
            engine.research_lane.decide(
                spec.id,
                action="drop",
                expected_revision=0,
                expected_decision_sha=preview.decision_sha,
                actor="alice",
            )

        # Exactly ONE research.decided event emitted for this decision_sha
        decided_events = [
            e
            for e in store.list_events_by_types(["research.decided"], run_ids=[attempt.run_id])
            if e.payload.get("decision_sha") == preview.decision_sha
        ]
        assert len(decided_events) == 1

        # CLOSED archival NEVER satisfies downstream depends_on after restart
        downstream = SpecContract(
            id="FIX-010",
            slug="downstream-dep",
            title="Depends on closed spike",
            kind=SpecKind.FIX,
            status=SpecStatus.READY,
            target_branch="main",
            depends_on=["SPIKE-001"],
            allowed_paths=["app/"],
            body_markdown="## Goal\nDownstream.\n",
        )
        by_id = {s.id: s for s in spec_store.list_specs(include_archived=True)}
        assert engine.runtime.are_dependencies_merged(downstream, by_id) is False
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. DEFER, DROP (Audited & Infra-Aborted), PROMOTE Rejection & Content Conflict
# ---------------------------------------------------------------------------


def test_defer_atomic_zero_outbox_promote_fail_closed_and_infra_aborted_drop(
    tmp_path: Path, temp_repo: Path
) -> None:
    # A: Audited attempt -> DEFER stays open across restart, PROMOTE fails closed, then DROP closes
    engine, spec_store, store, paths, _plan, spec = _setup_research_env(tmp_path, temp_repo)
    try:
        runs = engine.tick(spec_id=spec.id)
        assert runs[0].needs_human_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED

        # PROMOTE rejects --to spike fail-closed, while valid --to feat previews non-mutatingly
        with pytest.raises(ResearchCloseoutError, match="Invalid --to target kind for PROMOTE"):
            engine.research_lane.preview(spec.id, action="promote", target_kind=SpecKind.SPIKE)
        promote_prev = engine.research_lane.preview(
            spec.id, action="promote", target_kind=SpecKind.FEAT
        )
        assert promote_prev.action == "PROMOTE"
        assert promote_prev.reserved_spec_id == "FEAT-001"
        assert list(paths.experiments_docs_dir.iterdir()) == []

        # DEFER settles atomically in SQLite with ZERO outbox rows and bumps active_revision
        defer_prev = engine.research_lane.preview(spec.id, action="defer", reason="Need more data")
        assert defer_prev.outbox_effects == ()
        assert defer_prev.active_revision == 0
        defer_res = engine.research_lane.decide(
            spec.id,
            action="defer",
            expected_revision=0,
            expected_decision_sha=defer_prev.decision_sha,
            reason="Need more data",
            actor="alice",
        )
        assert defer_res.action == "DEFER"
        assert defer_res.revision == 1
        assert store.list_research_outbox(decision_sha=defer_prev.decision_sha) == []
        assert list(paths.experiments_docs_dir.iterdir()) == []

        # Restart reconciler MUST keep DEFER open at RESEARCH_DECISION_REQUIRED (never archives!)
        assert engine.reconcile_interrupted_runs() == []
        live_spec = spec_store.get_spec(spec.id)
        assert live_spec.archived is False
        live_run = store.get_run(runs[0].id)
        assert live_run is not None
        assert live_run.phase == RunPhase.NEEDS_HUMAN
        assert live_run.needs_human_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED

        # Stale revision 0 now rejected; fresh preview reflects active_revision == 1
        drop_prev = engine.research_lane.preview(spec.id, action="drop", reason="Not worth it")
        assert drop_prev.active_revision == 1
        with pytest.raises(ResearchDecisionConflictError, match="Revision mismatch"):
            engine.research_lane.decide(
                spec.id,
                action="drop",
                expected_revision=0,
                expected_decision_sha=drop_prev.decision_sha,
                reason="Not worth it",
            )

        # Content mismatch on pre-existing report file halts fail-closed
        target_report = Path(next(iter(drop_prev.rendered_files)))
        target_report.write_text("CONFLICTING CONTENT\n", encoding="utf-8")
        with pytest.raises(ResearchDecisionConflictError, match="conflicting digest"):
            engine.research_lane.decide(
                spec.id,
                action="drop",
                expected_revision=1,
                expected_decision_sha=drop_prev.decision_sha,
                reason="Not worth it",
            )
        # Remove conflicting file, then startup recovery finishes the committed outbox cleanly!
        target_report.unlink()
        recovered = recover_pending_research_outbox(
            store=store,
            spec_store=spec_store,
            sandbox=engine.sandbox,
            state_dir=paths.state_dir,
            project_id="demo",
        )
        assert len(recovered) == 1
        assert recovered[0].run_phase == RunPhase.RESEARCH_CLOSED
        assert target_report.is_file()
        assert spec_store.get_spec(spec.id).status == SpecStatus.CLOSED
    finally:
        store.close()

    # B: Infra-aborted attempt (bundle_sha=None, audit_sha=None) supports explicit DROP!
    repo_b = tmp_path / "repo-b"
    repo_b.mkdir()
    _git(repo_b, "init", "-b", "main")
    _git(repo_b, "config", "user.name", "Test")
    _git(repo_b, "config", "user.email", "test@example.com")
    (repo_b / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo_b, "add", "README.md")
    _git(repo_b, "commit", "-m", "init")
    save_config(repo_b, ProjectConfig(project_name="demo-b", default_branch="main"))

    engine_b, spec_store_b, store_b, paths_b, _plan_b, spec_b = _setup_research_env(
        tmp_path / "b-env", repo_b, worker_mode="fail"
    )
    try:
        runs_b = engine_b.tick(spec_id=spec_b.id)
        assert runs_b[0].phase == RunPhase.NEEDS_HUMAN
        assert runs_b[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        att_b = store_b.get_latest_research_attempt(spec_b.id, project_id="demo")
        assert att_b is not None
        assert att_b.bundle_sha is None
        assert att_b.audit_sha is None

        # Preview DROP succeeds without bundle_sha/audit_sha; REWRITE/DEFER rejected
        with pytest.raises(ResearchCloseoutError, match="inadmissible"):
            engine_b.research_lane.preview(spec_b.id, action="rewrite")
        drop_b = engine_b.research_lane.preview(
            spec_b.id, action="drop", reason="Backend crashed repeatedly"
        )
        assert drop_b.outcome_tag == "infra_aborted"
        assert drop_b.bundle_sha is None
        assert drop_b.audit_sha is None
        res_b = engine_b.research_lane.decide(
            spec_b.id,
            action="drop",
            expected_revision=drop_b.active_revision,
            expected_decision_sha=drop_b.decision_sha,
            reason="Backend crashed repeatedly",
        )
        assert res_b.run_phase == RunPhase.RESEARCH_CLOSED
        assert spec_store_b.get_spec(spec_b.id).status == SpecStatus.CLOSED
        assert len(list(paths_b.experiments_docs_dir.glob("*-SPIKE-001-*.md"))) == 1
    finally:
        store_b.close()


# ---------------------------------------------------------------------------
# 4. Crash Recovery at Every Boundary + Expired-Lease Takeover + Stale Cancel
# ---------------------------------------------------------------------------


def test_crash_recovery_staging_launching_takeover_uncertain_and_stale_cancel(
    tmp_path: Path, temp_repo: Path
) -> None:
    class _StubBackend:
        def __init__(self) -> None:
            self.mode = "running"
            self.events_list: list[ResearchProgress | ExperimentTrial] = [
                ExperimentTrial(trial_id="t-rec-1", seq=1, state="completed", claimed_score=1.5)
            ]
            self.cancelled_handles: list[str] = []

        def ensure_started(self, request: ResearchRequest) -> ResearchJob:
            return ResearchJob(
                attempt_id=request.attempt_id,
                backend="local-sim",
                job_handle=f"job-{request.attempt_id}",
                request_sha=compute_research_request_sha(request),
                state="running",
            )

        def lookup(
            self, attempt_id: str, *, request_sha: str | None = None, epoch: int | None = None
        ) -> ResearchJob | None:
            _ = epoch
            if self.mode == "uncertain":
                raise ResearchLookupUncertainError("backend socket timed out")
            if self.mode == "absent":
                return None
            return ResearchJob(
                attempt_id=attempt_id,
                backend="local-sim",
                job_handle=f"job-{attempt_id}",
                request_sha=request_sha or DIGEST_A,
                state=self.mode,  # type: ignore[arg-type]
            )

        def events(
            self, job_handle: str, *, after_seq: int = 0
        ) -> Sequence[ResearchProgress | ExperimentTrial]:
            _ = job_handle
            return [e for e in self.events_list if e.seq > after_seq]

        def status(self, job_handle: str) -> ResearchJob:
            return ResearchJob(
                attempt_id="att",
                backend="local-sim",
                job_handle=job_handle,
                request_sha=DIGEST_A,
                state=self.mode,  # type: ignore[arg-type]
            )

        def collect(self, job_handle: str) -> ResearchArtifactBundle:
            raise AssertionError("not called in stub test")

        def cancel(self, job_handle: str, *, reason: str = "") -> ResearchJob:
            _ = reason
            self.cancelled_handles.append(job_handle)
            self.mode = "cancelled"
            return ResearchJob(
                attempt_id="att",
                backend="local-sim",
                job_handle=job_handle,
                request_sha=DIGEST_A,
                state="cancelled",
            )

    stub = _StubBackend()
    engine, _spec_store, store, _paths, _plan, spec = _setup_research_env(
        tmp_path, temp_repo, extra_backends={"local-sim": stub}
    )
    try:
        allocator = ResearchBudgetAllocator(store, engine.config.research_policy, project_id="demo")

        # Case 1: Crash in `staging` (request_sha is None) -> release budget & mark aborted
        claimed1 = engine.claim_spec_run(spec)
        assert claimed1 is not None
        run1, _ = claimed1
        assert allocator.outstanding_usage()["wall_seconds"] > 0
        rec1 = engine.reconcile_interrupted_runs()
        assert any(r.id == run1.id and r.phase == RunPhase.ABORTED for r in rec1)
        assert allocator.outstanding_usage()["wall_seconds"] == 0

        # Case 2: Crash in `launching` with confirmed `None` -> release budget & mark aborted
        claimed2 = engine.claim_spec_run(spec)
        assert claimed2 is not None
        run2, _ = claimed2
        att2 = store.get_active_research_attempt("demo", spec.id)
        assert att2 is not None and att2.epoch == 2
        store.finalize_research_prelaunch(att2.attempt_id, att2.epoch, request_sha=DIGEST_A)
        stub.mode = "absent"
        rec2 = engine.reconcile_interrupted_runs()
        assert any(r.id == run2.id and r.phase == RunPhase.ABORTED for r in rec2)
        assert allocator.outstanding_usage()["wall_seconds"] == 0

        # Case 3: Running with EXPIRED lease -> fenced takeover + event resume
        claimed3 = engine.claim_spec_run(spec)
        assert claimed3 is not None
        run3, _ = claimed3
        att3 = store.get_active_research_attempt("demo", spec.id)
        assert att3 is not None and att3.epoch == 3
        store.finalize_research_prelaunch(att3.attempt_id, att3.epoch, request_sha=DIGEST_A)
        store.update_research_attempt(
            att3.attempt_id,
            att3.epoch,
            substate="executing",
            job_handle=f"job-{att3.attempt_id}",
            lease_until="2020-01-01T00:00:00Z",
        )
        stub.mode = "running"
        rec3 = engine.reconcile_interrupted_runs()
        assert any(r.id == run3.id for r in rec3)
        refreshed3 = store.get_research_attempt(att3.attempt_id)
        assert refreshed3 is not None
        assert refreshed3.lease_until != "2020-01-01T00:00:00Z"
        assert refreshed3.lease_generation == att3.lease_generation + 1
        assert (
            store.update_research_attempt(
                att3.attempt_id,
                att3.epoch,
                lease_generation=att3.lease_generation,
                substate="failed",
            )
            is None
        )
        assert store.renew_research_attempt_lease(att3.attempt_id, att3.epoch) is None
        allocator.release_all_for_attempt(att3.attempt_id)
        assert allocator.outstanding_usage()["wall_seconds"] > 0
        assert refreshed3.last_seq == 1
        assert len(store.list_research_trials(att3.attempt_id)) == 1

        # Case 4: ResearchLookupUncertainError -> fence writes, retain budget, pause at CB
        stub.mode = "uncertain"
        rec4 = engine.reconcile_interrupted_runs()
        assert any(
            r.id == run3.id and r.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
            for r in rec4
        )
        # Budget reservation MUST still be retained!
        assert allocator.outstanding_usage()["wall_seconds"] > 0

        assert store.get_research_attempt(att3.attempt_id).lease_until is None
        engine.reconcile_interrupted_runs()
        assert len(store.list_events_by_types(["run.needs_human"], run_ids=[run3.id])) == 1
        stub.mode = "running"
        engine.reconcile_interrupted_runs()
        restored = store.get_run(run3.id)
        assert restored.phase == RunPhase.RESEARCHING and restored.needs_human_gate is None
        resumed = store.get_research_attempt(att3.attempt_id)
        assert restored.lease_expires_at == resumed.lease_until and resumed.lease_until
        assert resumed.verdict_json is None

        # Stale cancel targeting old epoch 2 MUST be rejected against current epoch 3!
        with pytest.raises(ResearchCloseoutError, match="Stale research cancel"):
            engine.research_lane.cancel_research_spec(
                spec.id, attempt_id=att2.attempt_id, epoch=att2.epoch
            )

        # Confirmed cancel on current (att3, epoch=3) succeeds, settles budget, emits CANCEL event
        stub.mode = "running"
        cancel_res = engine.research_lane.cancel_research_spec(
            spec.id, attempt_id=att3.attempt_id, epoch=att3.epoch, actor="ops", reason="stop now"
        )
        assert cancel_res.substate == "cancelled"
        assert cancel_res.run_phase == RunPhase.ABORTED.value
        assert f"job-{att3.attempt_id}" in stub.cancelled_handles
        assert allocator.outstanding_usage()["wall_seconds"] == 0
        cancel_events = [
            e
            for e in store.list_events_by_types(["research.decided"], run_ids=[run3.id])
            if e.payload.get("action") == "CANCEL"
        ]
        assert len(cancel_events) == 1

        # Cancelled research SPIKE MUST NOT relaunch on next tick for the same pinned spec_sha!
        assert engine.inspect_pending_work(spec_id=spec.id) == []
        assert engine.claim_spec_run(spec) is None
    finally:
        store.close()


def test_round1_depends_on_branch_policy_adapter_store_and_cold_no_live_job(
    tmp_path: Path, temp_repo: Path
) -> None:
    """Cover f1/f2/f4/f6: depends_on/branch policy, store-wired adapter, cold live-job check."""
    from forgecruise.factory import build_research_backend_factory

    engine, spec_store, store, paths, _plan, spec = _setup_research_env(tmp_path, temp_repo)
    try:
        # f6: Unmerged depends_on blocks research planning and claiming
        dep_feat = spec_store.create_spec(
            kind=SpecKind.FEAT,
            slug="upstream-dep",
            title="Upstream feature",
            target_branch="main",
            allowed_paths=["app/service.py"],
        )
        dep_spike = spec_store.save_spec(
            spec_store.create_spec(
                kind=SpecKind.SPIKE,
                slug="dependent-research",
                title="Dependent Research",
                target_branch="main",
                depends_on=[dep_feat.id],
                allowed_paths=["app/algo.py"],
            ).model_copy(update={"research": spec.research, "spec_review": True})
        )
        spec_store.mark_ready(dep_spike.id)
        dep_spike = spec_store.approve_spec(dep_spike.id)
        assert engine.inspect_pending_work(spec_id=dep_spike.id) == []
        assert engine.claim_spec_run(dep_spike) is None

        # f2: build_research_backend_factory(ctx, store=store) wires SQLite cross-check
        from types import SimpleNamespace

        ctx_like = SimpleNamespace(
            config=engine.config,
            state_dir=paths.state_dir,
            workspace_root=temp_repo,
            control_root=temp_repo,
            target_repo=temp_repo,
            worktrees_dir=paths.state_dir / "worktrees",
        )
        bf = build_research_backend_factory(ctx_like, store=store)  # type: ignore[arg-type]
        adapter = bf("local-sim")
        assert getattr(adapter, "_store", None) is store
        # Seed executing attempt in SQLite without local adapter JSON -> LookupUncertainError
        claimed = store.claim_research_attempt(
            project_id="demo",
            spec_id=spec.id,
            spec_sha=compute_spec_sha(spec),
            base_oid="1" * 40,
            policy_sha=spec.research.policy_sha,  # type: ignore[union-attr]
            backend="local-sim",
            budget=ResearchBudget(wall_seconds=60, trials=6, parallelism=1),
            branch_name="fc/research-SPIKE-001",
            target_branch="main",
        )
        assert claimed is not None
        _run, att = claimed
        store.finalize_research_prelaunch(
            att.attempt_id, att.epoch, request_sha=DIGEST_A, job_handle="local:ghost"
        )
        with pytest.raises(ResearchLookupUncertainError):
            adapter.lookup(att.attempt_id, request_sha=DIGEST_A)

        # f4: Cold coordinator (`_backends == {}`) still resolves backend & blocks live job on drop
        class _LiveBackend:
            def lookup(
                self, attempt_id: str, *, request_sha: str | None = None, epoch: int | None = None
            ) -> ResearchJob | None:
                _ = (request_sha, epoch)
                return ResearchJob(
                    attempt_id=attempt_id,
                    backend="local-sim",
                    job_handle="local:ghost",
                    request_sha=DIGEST_A,
                    state="running",
                )

        store.record_research_infra_pause(
            attempt_id=att.attempt_id,
            epoch=att.epoch,
            run_id=att.run_id,
            spec_id=spec.id,
            reason="infra abort while job still alive",
            suggested_cli="forgecruise research preview SPIKE-001 --action drop",
            outcome="infra_aborted",
            new_substate="failed",
        )
        cold_lane = engine.research_lane
        cold_lane._backends.clear()
        cold_lane._backend_factory = lambda _name: _LiveBackend()  # type: ignore[assignment,return-value]
        prev = cold_lane.preview(spec.id, action="drop", reason="try drop")
        with pytest.raises(ResearchCloseoutError, match="still 'running'"):
            cold_lane.decide(
                spec.id,
                action="drop",
                expected_revision=prev.active_revision,
                expected_decision_sha=prev.decision_sha,
                reason="try drop",
                actor="alice",
            )
    finally:
        store.close()


def test_round1_recovered_deadline_scoped_reconcile_leases_redaction_and_cancel(
    tmp_path: Path, temp_repo: Path
) -> None:
    """Cover f3/f5/f8/f9/f10/f11: deadline cancel, scoped reconcile, lease clear, JSON redact."""

    class _FlexBackend:
        def __init__(self) -> None:
            self.cancel_return_state: str = "cancelled"
            self.cancelled_handles: list[str] = []
            self.raise_uncertain_on_start = False

        def ensure_started(self, request: ResearchRequest) -> ResearchJob:
            if self.raise_uncertain_on_start:
                raise ResearchLookupUncertainError("spawn timeout uncertain")
            return ResearchJob(
                attempt_id=request.attempt_id,
                backend="local-sim",
                job_handle=f"job-{request.attempt_id}",
                request_sha=compute_research_request_sha(request),
                state="running",
            )

        def lookup(
            self, attempt_id: str, *, request_sha: str | None = None, epoch: int | None = None
        ) -> ResearchJob | None:
            _ = epoch
            return ResearchJob(
                attempt_id=attempt_id,
                backend="local-sim",
                job_handle=f"job-{attempt_id}",
                request_sha=request_sha or DIGEST_A,
                state="running",
            )

        def events(
            self, job_handle: str, *, after_seq: int = 0
        ) -> Sequence[ResearchProgress | ExperimentTrial]:
            _ = (job_handle, after_seq)
            return []

        def status(self, job_handle: str) -> ResearchJob:
            return ResearchJob(
                attempt_id="att",
                backend="local-sim",
                job_handle=job_handle,
                request_sha=DIGEST_A,
                state="running",
            )

        def collect(self, job_handle: str) -> ResearchArtifactBundle:
            raise AssertionError("not called")

        def cancel(self, job_handle: str, *, reason: str = "") -> ResearchJob:
            _ = reason
            self.cancelled_handles.append(job_handle)
            return ResearchJob(
                attempt_id="att",
                backend="local-sim",
                job_handle=job_handle,
                request_sha=DIGEST_A,
                state=self.cancel_return_state,  # type: ignore[arg-type]
            )

    stub = _FlexBackend()
    engine, spec_store, store, _paths, _plan, spec = _setup_research_env(
        tmp_path, temp_repo, extra_backends={"local-sim": stub}
    )
    try:
        # f5: Scoped reconcile excludes in-flight staging run!
        claimed = engine.claim_spec_run(spec)
        assert claimed is not None
        run1, _ = claimed
        att1 = store.get_active_research_attempt("demo", spec.id)
        assert att1 is not None
        rec_excluded = engine.research_lane.reconcile_research_state(exclude_run_ids={run1.id})
        assert rec_excluded == []
        still_staging = store.get_research_attempt(att1.attempt_id)
        assert still_staging is not None and still_staging.substate == "staging"

        # f3: Recovered live job past deadline_at cancels & settles instead of renewing 600s lease!
        store.finalize_research_prelaunch(
            att1.attempt_id, att1.epoch, request_sha=DIGEST_A, job_handle=f"job-{att1.attempt_id}"
        )
        store.update_research_attempt(att1.attempt_id, att1.epoch, substate="executing")
        with store._write_tx():  # noqa: SLF001
            store._conn.execute(  # noqa: SLF001
                "UPDATE research_attempts SET deadline_at = ? WHERE attempt_id = ?",
                ("2020-01-01T00:00:00Z", att1.attempt_id),
            )
        rec_expired = engine.research_lane.reconcile_research_state()
        assert any(r.id == run1.id and r.phase == RunPhase.ABORTED for r in rec_expired)
        assert f"job-{att1.attempt_id}" in stub.cancelled_handles
        # f9: Lease cleared on terminal run (preserve_newer_lease=False) & renew refuses terminal!
        final_run1 = store.get_run(run1.id)
        assert final_run1 is not None and final_run1.lease_expires_at is None
        assert store.renew_research_attempt_lease(att1.attempt_id, att1.epoch) is None

        # f11: Non-terminal backend.cancel() return fails closed and retains unknown budget!
        spike2 = spec_store.save_spec(
            spec_store.create_spec(
                kind=SpecKind.SPIKE,
                slug="nonterm-cancel",
                title="Nonterminal Cancel",
                target_branch="main",
                allowed_paths=["app/algo.py"],
            ).model_copy(update={"research": spec.research, "spec_review": True})
        )
        spec_store.mark_ready(spike2.id)
        spike2 = spec_store.approve_spec(spike2.id)
        claimed2 = engine.claim_spec_run(spike2)
        assert claimed2 is not None
        run2, _ = claimed2
        att2 = store.get_active_research_attempt("demo", spike2.id)
        assert att2 is not None
        store.finalize_research_prelaunch(
            att2.attempt_id, att2.epoch, request_sha=DIGEST_A, job_handle=f"job-{att2.attempt_id}"
        )
        store.update_research_attempt(att2.attempt_id, att2.epoch, substate="executing")
        stub.cancel_return_state = "running"
        with pytest.raises(ResearchCloseoutError, match="non-terminal state"):
            engine.research_lane.cancel_research_spec(
                spike2.id, attempt_id=att2.attempt_id, epoch=att2.epoch, actor="ops"
            )
        allocator = ResearchBudgetAllocator(store, engine.config.research_policy, project_id="demo")
        assert allocator.outstanding_usage()["wall_seconds"] > 0

        # f8: Header-style secret in verdict rationale preserves valid JSON after redaction!
        paused = store.record_research_audit_and_pause(
            attempt_id=att2.attempt_id,
            epoch=att2.epoch,
            run_id=run2.id,
            project_id="demo",
            spec_id=spike2.id,
            owner=None,
            bundle_sha=DIGEST_A,
            audit_sha=DIGEST_B,
            auditor_report_sha=DIGEST_C,
            verdict_payload={
                "finding": "supported",
                "rationale": "Leaked PRIVATE-TOKEN: super-secret-value here",
                "admissible_actions": ["DROP", "DEFER"],
            },
            reason="Audit done PRIVATE-TOKEN: super-secret-value",
            suggested_cli="forgecruise research show SPIKE-002",
            finding="supported",
            admissible_actions=["DROP", "DEFER"],
        )
        assert paused is not None
        paused_run2, paused_att2 = paused
        assert paused_run2.lease_expires_at is None
        parsed_verdict = json.loads(paused_att2.verdict_json or "")
        assert parsed_verdict["finding"] == "supported"
        assert "super-secret-value" not in parsed_verdict["rationale"]
        assert "[REDACTED]" in parsed_verdict["rationale"]
        # f9: renew_research_attempt_lease refuses awaiting_decision attempts too
        assert store.renew_research_attempt_lease(att2.attempt_id, att2.epoch) is None

        # f10: ensure_started raising ResearchLookupUncertainError retains budget + lookup_uncertain
        spike3 = spec_store.save_spec(
            spec_store.create_spec(
                kind=SpecKind.SPIKE,
                slug="uncertain-start",
                title="Uncertain Start",
                target_branch="main",
                allowed_paths=["app/algo.py"],
            ).model_copy(update={"research": spec.research, "spec_review": True})
        )
        spec_store.mark_ready(spike3.id)
        spike3 = spec_store.approve_spec(spike3.id)
        stub.raise_uncertain_on_start = True
        uncertain_run = engine.execute_spec(spike3)
        assert uncertain_run.phase == RunPhase.NEEDS_HUMAN
        assert uncertain_run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert uncertain_run.lease_expires_at is None
        att3 = store.get_latest_research_attempt(spike3.id, project_id="demo")
        assert att3 is not None
        summary3 = allocator.summarize_attempt_budget(att3.attempt_id)
        assert len(summary3["unknown_allocations"]) == 2
    finally:
        store.close()


def test_round1_outbox_isolation_rewrite_clamp_path_hardening_and_projections(
    tmp_path: Path, temp_repo: Path
) -> None:
    """Cover f14/f15/f17/f18/f19: outbox isolation, long REWRITE, traversal/symlink, projections."""
    from forgecruise.engine._planner_rules import promotion_members_ready_for_runtime
    from forgecruise.projections import build_spec_views
    from forgecruise.research.closeout import recover_pending_research_outbox

    engine, spec_store, store, paths, _plan, spec = _setup_research_env(tmp_path, temp_repo)
    try:
        # f15: REWRITE succeeds on long title (>150 chars), long slug (>75 chars), allowed=['*']
        long_slug = "a" * 78
        long_title = "T" * 155
        spike_long = spec_store.save_spec(
            spec_store.create_spec(
                kind=SpecKind.SPIKE,
                slug=long_slug,
                title=long_title,
                target_branch="main",
                allowed_paths=["*"],
            ).model_copy(update={"research": spec.research, "spec_review": True})
        )
        c_long = store.claim_research_attempt(
            project_id="demo",
            spec_id=spike_long.id,
            spec_sha=compute_spec_sha(spike_long),
            base_oid="1" * 40,
            policy_sha=spec.research.policy_sha,  # type: ignore[union-attr]
            backend="local-sim",
            budget=ResearchBudget(wall_seconds=60, trials=6, parallelism=1),
            branch_name=f"fc/research-{spike_long.id}",
            target_branch="main",
        )
        assert c_long is not None
        r_long, a_long = c_long
        store.record_research_audit_and_pause(
            attempt_id=a_long.attempt_id,
            epoch=a_long.epoch,
            run_id=r_long.id,
            project_id="demo",
            spec_id=spike_long.id,
            owner=None,
            bundle_sha=DIGEST_A,
            audit_sha=DIGEST_B,
            auditor_report_sha=DIGEST_C,
            verdict_payload={
                "finding": "supported",
                "rationale": "ok",
                "admissible_actions": ["REWRITE", "DROP", "DEFER"],
            },
            reason="ok",
            suggested_cli="",
            finding="supported",
            admissible_actions=["REWRITE", "DROP", "DEFER"],
        )
        prev_long = engine.research_lane.preview(
            spike_long.id, action="rewrite", target_kind=SpecKind.FEAT, reason="ok"
        )
        assert prev_long.reserved_spec_id is not None

        # f17: Traversal pinned_date_override rejected fail-closed
        with pytest.raises(ResearchCloseoutError, match="Invalid pinned_date"):
            engine.research_lane.preview(
                spike_long.id,
                action="drop",
                pinned_date_override="../../escape",
            )

        # f17: Symlinked in/request.json rejected in _load_request_for_recovery
        ex_dir = paths.state_dir / "research" / "exchanges" / a_long.attempt_id / "in"
        ex_dir.mkdir(parents=True, exist_ok=True)
        outside_req = tmp_path / "outside-req.json"
        outside_req.write_text("{}", encoding="utf-8")
        (ex_dir / "request.json").symlink_to(outside_req)
        assert engine.research_lane._load_request_for_recovery(a_long, spike_long) is None

        # f14: Conflicted pending outbox #1 does NOT block recovery of pending outbox #2!
        c1 = store.claim_research_attempt(
            project_id="demo",
            spec_id=spec.id,
            spec_sha=compute_spec_sha(spec),
            base_oid="1" * 40,
            policy_sha=spec.research.policy_sha,  # type: ignore[union-attr]
            backend="local-sim",
            budget=ResearchBudget(wall_seconds=60, trials=6, parallelism=1),
            branch_name=f"fc/research-{spec.id}",
            target_branch="main",
        )
        assert c1 is not None
        r1, a1 = c1
        store.record_research_audit_and_pause(
            attempt_id=a1.attempt_id,
            epoch=a1.epoch,
            run_id=r1.id,
            project_id="demo",
            spec_id=spec.id,
            owner=None,
            bundle_sha=DIGEST_A,
            audit_sha=DIGEST_B,
            auditor_report_sha=DIGEST_C,
            verdict_payload={
                "finding": "supported",
                "rationale": "ok",
                "admissible_actions": ["DROP", "DEFER"],
            },
            reason="ok",
            suggested_cli="",
            finding="supported",
            admissible_actions=["DROP", "DEFER"],
        )
        prev1 = engine.research_lane.preview(spec.id, action="drop", reason="drop 1")
        prev2 = engine.research_lane.preview(spike_long.id, action="drop", reason="drop 2")
        # Commit both decisions as pending, then plant a conflicting file on disk for prev1!
        store.commit_research_decision(
            attempt_id=a1.attempt_id,
            epoch=a1.epoch,
            expected_revision=0,
            decision_sha=prev1.decision_sha,
            action="DROP",
            target_kind=None,
            actor="alice",
            reason="drop 1",
            verdict_json=prev1.verdict_json,
            rendered_digests=prev1.rendered_digests,
            outbox_rows=prev1.outbox_effects,
            project_id="demo",
            spec_id=spec.id,
            run_id=r1.id,
        )
        store.commit_research_decision(
            attempt_id=a_long.attempt_id,
            epoch=a_long.epoch,
            expected_revision=0,
            decision_sha=prev2.decision_sha,
            action="DROP",
            target_kind=None,
            actor="alice",
            reason="drop 2",
            verdict_json=prev2.verdict_json,
            rendered_digests=prev2.rendered_digests,
            outbox_rows=prev2.outbox_effects,
            project_id="demo",
            spec_id=spike_long.id,
            run_id=r_long.id,
        )
        conflict_target = Path(next(iter(prev1.rendered_files.keys())))
        conflict_target.parent.mkdir(parents=True, exist_ok=True)
        conflict_target.write_text("# pre-existing conflicting content\n", encoding="utf-8")

        recovered_outbox = recover_pending_research_outbox(
            store=store,
            spec_store=spec_store,
            sandbox=engine.sandbox,
            state_dir=paths.state_dir,
            project_id="demo",
        )
        # Decision #2 succeeded even though Decision #1 hit conflict!
        assert [r.spec_id for r in recovered_outbox] == [spike_long.id]
        conflict_evs = store.list_events_by_types(["research.outbox_conflict"], run_ids=[r1.id])
        assert len(conflict_evs) == 1

        assert not store.list_pending_terminal_research_decisions(project_id="demo")
        engine.reconcile_interrupted_runs()
        assert len(store.list_events_by_types(["research.outbox_conflict"], run_ids=[r1.id])) == 1

        # f18 & f19: Durable attempts excluded from promotion draining/projections & Gate #5 CLI
        spike_stripped = spec_store.create_spec(
            kind=SpecKind.SPIKE,
            slug="stripped-yaml",
            title="Stripped YAML Research",
            target_branch="feat/integration",
            allowed_paths=["app/algo.py"],
        )
        c3 = store.claim_research_attempt(
            project_id="demo",
            spec_id=spike_stripped.id,
            spec_sha=compute_spec_sha(spike_stripped),
            base_oid="1" * 40,
            policy_sha=DIGEST_A,
            backend="local-sim",
            budget=ResearchBudget(wall_seconds=60, trials=6, parallelism=1),
            branch_name=f"fc/research-{spike_stripped.id}",
            target_branch="feat/integration",
        )
        assert c3 is not None
        r3, a3 = c3
        # Pause at Gate #5 with suggested_cli=None so projections.py fallback runs!
        store.update_run(
            r3.model_copy(
                update={
                    "phase": RunPhase.NEEDS_HUMAN,
                    "needs_human_gate": NeedsHumanGate.RESEARCH_DECISION_REQUIRED,
                    "suggested_cli": None,
                    "lease_expires_at": None,
                    "lease_owner_pid": None,
                }
            ),
            preserve_newer_lease=False,
        )
        promo = spec_store.create_promotion_spec(
            promote_from="feat/integration",
            target_branch="main",
            title="Promote integration",
        )
        all_specs = spec_store.list_specs(include_archived=True)
        assert spike_stripped.id not in promo.depends_on
        # No implicit promotion edge back to a research-only member.
        with_dependency = spike_stripped.model_copy(update={"depends_on": [promo.id]})
        assert not spec_store.validate_dependency_graph([with_dependency, promo])
        # Durable research attempt MUST NOT block promotion draining!
        assert promotion_members_ready_for_runtime(engine.runtime, promo, all_specs) is True
        views = {v.id: v for v in build_spec_views(store, all_specs)}
        assert spike_stripped.id not in views[promo.id].branch_member_ids
        assert (
            views[spike_stripped.id].suggested_cli
            == f"forgecruise research show {spike_stripped.id}"
        )
    finally:
        store.close()


def test_round2_spawn_failure_lookup_uncertain_recovery_resume_and_missing_spec_cancel(
    tmp_path: Path, temp_repo: Path
) -> None:
    """Cover r1-f1, r1-f2, r1-f3: spawn fail->DROP, lookup_uncertain->failed, resume, cancel."""
    from forgecruise.research.process import ResearchLaunchError

    class _Round2Backend:
        def __init__(self) -> None:
            self.fail_spawn = False
            self.lookup_state: str = "failed"
            self.cancelled_handles: list[str] = []

        def ensure_started(self, request: ResearchRequest) -> ResearchJob:
            if self.fail_spawn:
                self.lookup_state = "failed"
                raise ResearchLaunchError("subprocess.Popen OSError: ENOENT")
            return ResearchJob(
                attempt_id=request.attempt_id,
                backend="local-sim",
                job_handle=f"job-{request.attempt_id}",
                request_sha=compute_research_request_sha(request),
                state="running",
            )

        def lookup(
            self, attempt_id: str, *, request_sha: str | None = None, epoch: int | None = None
        ) -> ResearchJob | None:
            _ = epoch
            return ResearchJob(
                attempt_id=attempt_id,
                backend="local-sim",
                job_handle=f"job-{attempt_id}",
                request_sha=request_sha or DIGEST_A,
                state=self.lookup_state,  # type: ignore[arg-type]
            )

        def events(
            self, job_handle: str, *, after_seq: int = 0
        ) -> Sequence[ResearchProgress | ExperimentTrial]:
            _ = (job_handle, after_seq)
            return []

        def status(self, job_handle: str) -> ResearchJob:
            return ResearchJob(
                attempt_id="att",
                backend="local-sim",
                job_handle=job_handle,
                request_sha=DIGEST_A,
                state=self.lookup_state,  # type: ignore[arg-type]
            )

        def collect(self, job_handle: str) -> ResearchArtifactBundle:
            raise AssertionError("not called")

        def cancel(self, job_handle: str, *, reason: str = "") -> ResearchJob:
            _ = reason
            self.cancelled_handles.append(job_handle)
            self.lookup_state = "cancelled"
            return ResearchJob(
                attempt_id="att",
                backend="local-sim",
                job_handle=job_handle,
                request_sha=DIGEST_A,
                state="cancelled",
            )

    stub = _Round2Backend()
    engine, spec_store, store, _paths, _plan, spec = _setup_research_env(
        tmp_path, temp_repo, extra_backends={"local-sim": stub}
    )
    try:
        allocator = ResearchBudgetAllocator(store, engine.config.research_policy, project_id="demo")

        # r1-f1 (A): Post-prelaunch spawn failure with lookup() == ResearchJob(state='failed')
        # settles budget and pauses as `infra_aborted` (so DROP works cleanly!)
        stub.fail_spawn = True
        run_spawn = engine.execute_spec(spec)
        assert run_spawn.phase == RunPhase.NEEDS_HUMAN
        assert run_spawn.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert allocator.outstanding_usage()["wall_seconds"] == 0
        att_spawn = store.get_latest_research_attempt(spec.id, project_id="demo")
        assert att_spawn is not None and att_spawn.substate == "failed"
        assert json.loads(att_spawn.verdict_json or "{}")["outcome"] == "infra_aborted"
        prev_spawn = engine.research_lane.preview(spec.id, action="drop", reason="spawn failed")
        drop_spawn = engine.research_lane.decide(
            spec.id,
            action="drop",
            expected_revision=prev_spawn.active_revision,
            expected_decision_sha=prev_spawn.decision_sha,
            reason="spawn failed",
            actor="alice",
        )
        assert drop_spawn.run_phase == RunPhase.RESEARCH_CLOSED.value

        # r1-f1 (B): Attempt previously paused as `lookup_uncertain` transitions verdict_json
        # cleanly to `infra_aborted` once reconcile confirms `job.state == 'failed'`!
        spike_unc = spec_store.save_spec(
            spec_store.create_spec(
                kind=SpecKind.SPIKE,
                slug="uncertain-then-failed",
                title="Uncertain then failed",
                target_branch="main",
                allowed_paths=["app/algo.py"],
            ).model_copy(update={"research": spec.research, "spec_review": True})
        )
        spec_store.mark_ready(spike_unc.id)
        spike_unc = spec_store.approve_spec(spike_unc.id)
        claimed_unc = engine.claim_spec_run(spike_unc)
        assert claimed_unc is not None
        run_unc, _ = claimed_unc
        att_unc = store.get_active_research_attempt("demo", spike_unc.id)
        assert att_unc is not None
        store.finalize_research_prelaunch(
            att_unc.attempt_id,
            att_unc.epoch,
            request_sha=DIGEST_A,
            job_handle=f"job-{att_unc.attempt_id}",
        )
        store.update_research_attempt(att_unc.attempt_id, att_unc.epoch, substate="executing")
        store.record_research_infra_pause(
            attempt_id=att_unc.attempt_id,
            epoch=att_unc.epoch,
            run_id=run_unc.id,
            spec_id=spike_unc.id,
            reason="temporary lookup failure",
            suggested_cli=f"forgecruise research cancel {spike_unc.id}",
            outcome="lookup_uncertain",
            new_substate=None,
        )
        stub.lookup_state = "failed"
        rec_unc = engine.research_lane.reconcile_research_state()
        assert any(r.id == run_unc.id for r in rec_unc)
        att_unc_after = store.get_research_attempt(att_unc.attempt_id)
        assert att_unc_after is not None and att_unc_after.substate == "failed"
        assert json.loads(att_unc_after.verdict_json or "{}")["outcome"] == "infra_aborted"
        prev_unc = engine.research_lane.preview(spike_unc.id, action="drop", reason="recovered")
        drop_unc = engine.research_lane.decide(
            spike_unc.id,
            action="drop",
            expected_revision=prev_unc.active_revision,
            expected_decision_sha=prev_unc.decision_sha,
            reason="recovered",
            actor="alice",
        )
        assert drop_unc.run_phase == RunPhase.RESEARCH_CLOSED.value

        # r1-f2: `resume_recovered_research_attempt` with unrecoverable request while job is live
        # MUST NOT mark substate='failed'/infra_aborted; retains budget & stays active for deadline!
        spike_live = spec_store.save_spec(
            spec_store.create_spec(
                kind=SpecKind.SPIKE,
                slug="live-unrecoverable-req",
                title="Live unrecoverable request",
                target_branch="main",
                allowed_paths=["app/algo.py"],
            ).model_copy(update={"research": spec.research, "spec_review": True})
        )
        spec_store.mark_ready(spike_live.id)
        spike_live = spec_store.approve_spec(spike_live.id)
        claimed_live = engine.claim_spec_run(spike_live)
        assert claimed_live is not None
        run_live, _ = claimed_live
        att_live = store.get_active_research_attempt("demo", spike_live.id)
        assert att_live is not None
        store.finalize_research_prelaunch(
            att_live.attempt_id,
            att_live.epoch,
            request_sha=DIGEST_A,
            job_handle=f"job-{att_live.attempt_id}",
        )
        att_live = (
            store.update_research_attempt(att_live.attempt_id, att_live.epoch, substate="executing")
            or att_live
        )
        stub.lookup_state = "running"
        resumed_run = engine.research_lane.resume_recovered_research_attempt(spike_live, att_live)
        assert resumed_run.phase == RunPhase.NEEDS_HUMAN
        assert resumed_run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        live_after = store.get_research_attempt(att_live.attempt_id)
        assert live_after is not None and live_after.substate == "executing"
        assert json.loads(live_after.verdict_json or "{}")["outcome"] == "lookup_uncertain"
        assert any(
            a.attempt_id == att_live.attempt_id
            for a in store.list_active_research_attempts(project_id="demo")
        )
        assert (
            len(allocator.summarize_attempt_budget(att_live.attempt_id)["unknown_allocations"]) == 2
        )
        assert engine.research_lane.reconcile_research_state() == []
        assert store.get_run(run_live.id).phase == RunPhase.NEEDS_HUMAN
        assert len(store.list_events_by_types(["run.needs_human"], run_ids=[run_live.id])) == 1
        engine.config.research_policy.enabled = False
        # When deadline later expires, reconcile STILL revisits and cancels the live job!
        with store._write_tx():  # noqa: SLF001
            store._conn.execute(  # noqa: SLF001
                "UPDATE research_attempts SET deadline_at = ? WHERE attempt_id = ?",
                ("2020-01-01T00:00:00Z", att_live.attempt_id),
            )
        rec_deadline = engine.research_lane.reconcile_research_state()
        assert any(r.id == run_live.id and r.phase == RunPhase.ABORTED for r in rec_deadline)
        assert f"job-{att_live.attempt_id}" in stub.cancelled_handles
        assert allocator.outstanding_usage()["wall_seconds"] == 0

        engine.config.research_policy.enabled = True
        # r1-f3: cancel_research_spec rejects cross-project attempt_id AND succeeds when spec.md
        # is deleted/missing while backend job is live!
        spike_del = spec_store.save_spec(
            spec_store.create_spec(
                kind=SpecKind.SPIKE,
                slug="deleted-spec-cancel",
                title="Deleted spec cancel",
                target_branch="main",
                allowed_paths=["app/algo.py"],
            ).model_copy(update={"research": spec.research, "spec_review": True})
        )
        spec_store.mark_ready(spike_del.id)
        spike_del = spec_store.approve_spec(spike_del.id)
        claimed_del = engine.claim_spec_run(spike_del)
        assert claimed_del is not None
        _run_del, _ = claimed_del
        att_del = store.get_active_research_attempt("demo", spike_del.id)
        assert att_del is not None
        store.finalize_research_prelaunch(
            att_del.attempt_id,
            att_del.epoch,
            request_sha=DIGEST_A,
            job_handle=f"job-{att_del.attempt_id}",
        )
        store.update_research_attempt(att_del.attempt_id, att_del.epoch, substate="executing")

        # Cross-project attempt_id rejected (seeded under `other-proj` for same spec_id check)
        other_claimed = store.claim_research_attempt(
            project_id="other-proj",
            spec_id="SPIKE-999",
            spec_sha=DIGEST_B,
            base_oid="1" * 40,
            policy_sha=DIGEST_A,
            backend="local-sim",
            budget=ResearchBudget(wall_seconds=30, trials=4, parallelism=1),
            branch_name="fc/research-other",
            target_branch="main",
        )
        assert other_claimed is not None
        _other_run, other_att = other_claimed
        with pytest.raises(ResearchCloseoutError, match="not found"):
            engine.research_lane.cancel_research_spec(
                "SPIKE-999",
                attempt_id=other_att.attempt_id,
                epoch=other_att.epoch,
                actor="ops",
            )

        # Delete spec.md from disk, then cancel MUST still terminate backend job & settle budget!
        assert spike_del.file_path is not None
        spec_file = temp_repo / spike_del.file_path
        spec_file.unlink()
        stub.lookup_state = "running"
        cancel_res = engine.research_lane.cancel_research_spec(
            spike_del.id,
            attempt_id=att_del.attempt_id,
            epoch=att_del.epoch,
            actor="ops",
            reason="emergency cancel after spec deletion",
        )
        assert cancel_res.substate == "cancelled"
        assert cancel_res.run_phase == RunPhase.ABORTED.value
        assert f"job-{att_del.attempt_id}" in stub.cancelled_handles
        assert allocator.outstanding_usage()["wall_seconds"] == 0
    finally:
        store.close()


def test_staging_hold_releases_without_cancel_and_stale_cancel_cannot_release(
    tmp_path: Path,
    temp_repo: Path,
) -> None:
    engine, _, store, _, _, spec = _setup_research_env(tmp_path, temp_repo)
    with store:
        lane = engine.research_lane
        run, _ = lane.claim_research_spec(spec)
        att = store.get_active_research_attempt("demo", spec.id)
        assert att is not None
        store.apply_spec_hold(spec_id=spec.id, held=True, reason="freeze", actor="alice")
        assert lane.execute_research_spec(spec, claimed_run=run).phase == RunPhase.ABORTED
        assert not store.list_events_by_types(["research.decided"], run_ids=[run.id])
        assert not any(store.get_outstanding_research_budget().values())
        store.apply_spec_hold(spec_id=spec.id, held=False, reason=None, actor="alice")
        new_run, _ = lane.claim_research_spec(spec)
        new_att = store.get_active_research_attempt("demo", spec.id)
        assert new_att is not None
        assert lane.execute_research_spec(spec, claimed_run=run).phase == RunPhase.ABORTED
        assert store.get_research_attempt(new_att.attempt_id) == new_att
        assert store.finalize_research_prelaunch(
            new_att.attempt_id, new_att.epoch, request_sha=DIGEST_A
        )
        assert (
            store.cancel_research_attempt_in_store(
                attempt_id=new_att.attempt_id,
                epoch=new_att.epoch,
                project_id="demo",
                spec_id=spec.id,
                owner=None,
                actor="bob",
                reason="stale staging snapshot",
                staging_only=True,
                settle=lambda: pytest.fail("must not release"),
            )
            is None
        )
        store.apply_spec_hold(spec_id=spec.id, held=True, reason="after intent", actor="alice")
        with pytest.raises(ValueError, match="no longer staging"):
            lane.execute_research_spec(spec, claimed_run=new_run)
        assert store.get_run(new_run.id).phase == RunPhase.RESEARCHING
        assert store.get_outstanding_research_budget()["wall_seconds"] > 0
        assert (
            store.record_research_infra_pause(
                attempt_id=att.attempt_id,
                epoch=att.epoch,
                run_id=run.id,
                spec_id=spec.id,
                reason="late failure",
                suggested_cli="",
                new_substate=None,
            )
            is None
        )
        assert store.get_run(run.id).phase == RunPhase.ABORTED
        assert (
            store.record_research_infra_pause(
                attempt_id=new_att.attempt_id,
                epoch=new_att.epoch,
                run_id="missing",
                spec_id=spec.id,
                reason="wrong run",
                suggested_cli="",
            )
            is None
        )
        assert store.get_research_attempt(new_att.attempt_id).substate == "launching"


def test_audit_crash_recovery_and_cancel_preserve_sealed_verdict(
    tmp_path: Path, temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, store, _, _, spec = _setup_research_env(tmp_path, temp_repo)
    with store:
        lane = engine.research_lane
        with monkeypatch.context() as patch:

            def crash(**kwargs: Any) -> None:
                raise InterruptedError("audit interrupted")

            patch.setattr("forgecruise.engine.research_lane.audit_research_bundle", crash)
            with pytest.raises(InterruptedError):
                lane.execute_research_spec(spec)
        att = store.get_active_research_attempt("demo", spec.id)
        assert att.substate == "auditing" and att.bundle_sha
        assert store.get_outstanding_research_budget()["wall_seconds"] > 0
        lane._requests_by_attempt.clear()
        lane._exchanges_by_attempt.clear()
        lane._backends.clear()
        engine.reconcile_interrupted_runs()
        audited = store.get_research_attempt(att.attempt_id)
        assert audited.substate == "awaiting_decision" and audited.audit_sha
        assert not any(store.get_outstanding_research_budget().values())
        assert (
            store.record_research_infra_pause(
                attempt_id=att.attempt_id,
                epoch=att.epoch,
                run_id=att.run_id,
                spec_id=spec.id,
                reason="late uncertain lookup",
                suggested_cli="",
                new_substate=None,
            )
            is None
        )
        monkeypatch.setattr(
            lane, "_resolve_backend", lambda *_: pytest.fail("audited job was probed")
        )
        lane.cancel_research_spec(spec.id)
        assert store.get_research_attempt(att.attempt_id).verdict_json == audited.verdict_json


@pytest.mark.parametrize("outcome", ["failed", "succeeded", "sequence_conflict", "id_conflict"])
def test_recovery_settles_unavailable_spec_or_conflicting_trials(
    tmp_path: Path, temp_repo: Path, outcome: str
) -> None:
    class Backend:
        def lookup(self, attempt_id: str, **kwargs: Any) -> ResearchJob:
            return ResearchJob(
                attempt_id=attempt_id,
                job_handle="handle",
                backend="local-sim",
                request_sha=DIGEST_A,
                state="running" if outcome.endswith("conflict") else outcome,
            )

        def events(self, job_handle: str, *, after_seq: int) -> list[ExperimentTrial]:
            one = ExperimentTrial(trial_id="one", seq=1, state="completed")
            return [
                one,
                one.model_copy(
                    update={"trial_id": "two"} if outcome == "sequence_conflict" else {"seq": 2}
                ),
            ]

        def cancel(self, job_handle: str, *, reason: str) -> ResearchJob:
            return self.lookup("att").model_copy(update={"state": "cancelled"})

    engine, spec_store, store, _, _, spec = _setup_research_env(
        tmp_path, temp_repo, extra_backends={"local-sim": Backend()}
    )
    with store:
        run, _ = engine.research_lane.claim_research_spec(spec)
        att = store.get_active_research_attempt("demo", spec.id)
        assert att is not None
        store.finalize_research_prelaunch(att.attempt_id, att.epoch, request_sha=DIGEST_A)
        if outcome in {"failed", "succeeded"}:
            spec_store._spec_file_for(spec).unlink()
        engine.research_lane.reconcile_research_state()
        assert store.get_research_attempt(att.attempt_id).substate == "failed"
        paused = store.get_run(run.id)
        assert paused.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        if outcome.endswith("conflict"):
            assert "trial integrity conflict" in paused.status_reason
        assert not any(store.get_outstanding_research_budget().values())


def test_closeout_rejects_symlinks_and_respects_safe_cleanup_refusal(
    tmp_path: Path, temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forgecruise.workspace import WorkspaceError

    engine, spec_store, store, paths, _, spec = _setup_research_env(tmp_path, temp_repo)
    with store:
        lane = engine.research_lane
        run = lane.execute_research_spec(spec)
        for directory in (paths.experiments_docs_dir, paths.adr_docs_dir):
            directory.rmdir()
            directory.symlink_to(tmp_path, target_is_directory=True)
            with pytest.raises(ResearchDecisionConflictError, match="symlink"):
                lane.preview(spec.id, action="rewrite", target_kind=SpecKind.FEAT, include_adr=True)
            directory.unlink()
            directory.mkdir()
        assert not store.list_research_outbox()
        preview = lane.preview(spec.id, action="drop")
        wt = tmp_path / "refused-worktree"
        wt.mkdir()
        store.update_run(run.model_copy(update={"worktree_path": str(wt), "head_sha": "a" * 40}))

        def refuse(*args: Any, **kwargs: Any) -> None:
            raise WorkspaceError("branch mismatch")

        monkeypatch.setattr(engine.sandbox, "safe_cleanup_worktree", refuse)
        monkeypatch.setattr(
            engine.sandbox, "cleanup_worktree", lambda *_: pytest.fail("forced cleanup")
        )
        with pytest.raises(ResearchDecisionConflictError, match="branch mismatch"):
            lane.decide(
                spec.id,
                action="drop",
                expected_revision=0,
                expected_decision_sha=preview.decision_sha,
            )
        assert wt.exists() and not spec_store.get_spec(spec.id).archived
        monkeypatch.setattr(engine.sandbox, "safe_cleanup_worktree", lambda *a, **kw: None)

        def reject_archive(*args: Any) -> None:
            raise SpecValidationError("occupied archive")

        monkeypatch.setattr(spec_store, "archive_closed_spec", reject_archive)
        for _ in range(2):
            lane.reconcile_research_state()
        assert len(store.list_events_by_types(["research.outbox_conflict"], run_ids=[run.id])) == 1
        assert store.get_run(run.id).phase == RunPhase.NEEDS_HUMAN


def test_controller_plan_lookup_pins_seal_and_rejects_symlink(
    tmp_path: Path, temp_repo: Path
) -> None:
    from dataclasses import asdict

    from forgecruise.factory import load_research_plan

    _, _, store, paths, plan, spec = _setup_research_env(tmp_path, temp_repo)
    with store:
        path = paths.state_dir / "research" / "plans" / f"{plan.compute_seal_sha()}.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(asdict(plan)))
        assert load_research_plan(paths.state_dir, spec) == plan
        original = path.rename(path.with_suffix(".saved"))
        path.write_text(json.dumps({**asdict(plan), "direction": "minimize"}))
        assert load_research_plan(paths.state_dir, spec) is None
        path.unlink()
        path.symlink_to(original)
        assert load_research_plan(paths.state_dir, spec) is None


def test_cancel_waits_for_controller_replay_before_releasing_reservation(
    tmp_path: Path, temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    engine, _, store, _, _, spec = _setup_research_env(tmp_path, temp_repo)
    lane = engine.research_lane
    started, stopping, release = threading.Event(), threading.Event(), threading.Event()

    def replay(request):
        from forgecruise.workspace import BoundedSubprocessResult

        started.set()
        assert request.stop_event.wait(10)
        stopping.set()
        assert release.wait(10)
        return BoundedSubprocessResult(143, "", "", 1, cancelled=True)

    monkeypatch.setattr(lane._verify_executor, "execute", replay)
    with store, ThreadPoolExecutor(max_workers=2) as pool:
        worker = pool.submit(lane.execute_research_spec, spec)
        assert started.wait(10)
        cancel = pool.submit(lane.cancel_research_spec, spec.id)
        try:
            assert stopping.wait(10)
            assert not cancel.done()
            assert store.get_outstanding_research_budget()["wall_seconds"] > 0
        finally:
            release.set()
        assert cancel.result(timeout=10).substate == "cancelled"
        worker.result(timeout=10)
        assert not any(store.get_outstanding_research_budget().values())


def test_scheduler_recovered_audit_uses_research_slot_off_main_thread(
    tmp_path: Path, temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from forgecruise.scheduler import ConcurrentScheduler

    engine, _, store, _, _, spec = _setup_research_env(tmp_path, temp_repo)
    with store:
        lane = engine.research_lane

        def crash(**kwargs):
            raise InterruptedError

        with monkeypatch.context() as patch:
            patch.setattr("forgecruise.engine.research_lane.audit_research_bundle", crash)
            with pytest.raises(InterruptedError):
                lane.execute_research_spec(spec)

        att = store.get_active_research_attempt("demo", spec.id)
        store.update_research_attempt(att.attempt_id, att.epoch, lease_until="2020-01-01T00:00:00Z")
        scheduler = ConcurrentScheduler(engine, global_max_concurrent_runs=1)
        main = threading.get_ident()
        threads = []
        original = lane._collect_and_audit

        def collect(**kwargs):
            threads.append(threading.get_ident())
            return original(**kwargs)

        monkeypatch.setattr(lane, "_collect_and_audit", collect)
        with ThreadPoolExecutor(max_workers=1) as pool:
            scheduler._revisit_expired_research(
                scheduler._projects, executor=pool, notify_done=lambda _: None
            )
            assert scheduler._count_live_slots_by_project() == ({"demo": 0}, 0)
            assert scheduler._free_research_slots() == 0
            (entry,) = scheduler._in_flight.values()
            assert (
                entry.future.result(timeout=10).needs_human_gate
                == NeedsHumanGate.RESEARCH_DECISION_REQUIRED
            )
        assert len(threads) == 1 and main not in threads


def test_replay_settlement_rolls_back_with_interrupted_verdict(
    tmp_path: Path, temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, store, _, _, spec = _setup_research_env(tmp_path, temp_repo)
    with store:
        update = store.update_run

        def interrupt(run, **kwargs):
            if run.needs_human_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED:
                raise InterruptedError
            return update(run, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(store, "update_run", interrupt)
            with pytest.raises(InterruptedError):
                engine.research_lane.execute_research_spec(spec)
        assert store.get_outstanding_research_budget()["wall_seconds"] > 0
        engine.reconcile_interrupted_runs()
        assert (
            store.get_latest_run_for_spec(spec.id).needs_human_gate
            == NeedsHumanGate.RESEARCH_DECISION_REQUIRED
        )
        assert not any(store.get_outstanding_research_budget().values())


def test_changed_spec_blocks_pending_outbox_recovery(
    tmp_path: Path, temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, specs, store, paths, _, spec = _setup_research_env(tmp_path, temp_repo)
    with store:
        lane = engine.research_lane
        lane.execute_research_spec(spec)
        preview = lane.preview(spec.id, action="drop", reason="closed")

        def interrupt(**kwargs):
            raise InterruptedError

        with monkeypatch.context() as patch:
            patch.setattr(
                "forgecruise.research.closeout.apply_research_outbox_for_decision", interrupt
            )
            with pytest.raises(InterruptedError):
                lane.decide(
                    spec.id,
                    action="drop",
                    reason="closed",
                    expected_revision=preview.active_revision,
                    expected_decision_sha=preview.decision_sha,
                )
        specs.save_spec(spec.model_copy(update={"allowed_paths": ["other/"]}))
        lane.reconcile_research_state()
        assert not specs.get_spec(spec.id).archived
        assert not list(paths.experiments_docs_dir.iterdir())
        assert store.list_research_decisions()[0]["status"] != "applied"
