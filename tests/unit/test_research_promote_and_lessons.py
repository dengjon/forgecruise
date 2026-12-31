"""Unit tests for clean-seed PROMOTE consumer & scoped research negative Lessons (FEAT-087)."""

from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from forgecruise.config import LessonPolicyConfig
from forgecruise.harness.lesson_health import compute_lesson_health
from forgecruise.harness.lessons import (
    FilesystemLessonStore,
    LessonInjector,
    render_lesson_prompt_block,
    select_lessons_within_budget,
)
from forgecruise.models import (
    CodingResult,
    Lesson,
    LessonStatus,
    NeedsHumanGate,
    ReviewRequest,
    RunPhase,
    SpecContract,
    SpecKind,
    SpecStatus,
    compute_spec_sha,
)
from forgecruise.projections import redact_lesson
from forgecruise.research.audit import ReplayEvaluationPlan, ScenarioFixture
from forgecruise.research.closeout import ResearchCloseoutError
from forgecruise.research.evidence_auditor import MockEvidenceSchemaAdapter
from forgecruise.research.models import (
    ResearchSeedBinding,
)
from forgecruise.research.seed import (
    ResearchSeedError,
    canonical_sealed_blob_path,
    consume_verified_research_seed,
    is_seeded_spec_admissible,
    resolve_companion_evidence_path,
)
from forgecruise.runners.mock import MockRunner
from forgecruise.specs import SpecNotFoundError
from pydantic import ValidationError

DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
BASE_OID = "1" * 40


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def test_clean_seed_promote_verified_import_and_tamper_rejection(
    tmp_path: Path, temp_repo: Path
) -> None:
    """End-to-end clean-seed PROMOTE -> admission -> single verified import -> tamper rejections."""
    from tests.unit.test_research_lane_and_closeout import _setup_research_env

    engine, spec_store, store, paths, _plan, spike = _setup_research_env(tmp_path, temp_repo)
    try:
        # 1. Run research SPIKE through deterministic replay + 0-Lessons auditor & skeptic
        runs = engine.tick(spec_id=spike.id)
        assert len(runs) == 1
        assert runs[0].needs_human_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED

        att = store.get_latest_research_attempt(spike.id, project_id="demo")
        assert att is not None
        assert att.auditor_report_sha is not None
        assert att.skeptic_report_sha is not None
        original_base_oid = att.base_oid

        # 2. Strictly non-mutating `preview --action promote --to feat` (NO SHA/revision needed!)
        # Verify ZERO mutation to `.git/worktrees` or `verify_scratch_root`.
        git_worktrees_dir = temp_repo / ".git" / "worktrees"
        wt_before = (
            sorted(p.name for p in git_worktrees_dir.iterdir())
            if git_worktrees_dir.exists()
            else None
        )
        scratch_root = engine.sandbox.verify_scratch_root
        scratch_before = (
            sorted(p.name for p in scratch_root.iterdir()) if scratch_root.exists() else None
        )
        preview = engine.research_lane.preview(
            spike.id,
            action="promote",
            target_kind=SpecKind.FEAT,
            reason="Verified gain; promote verified seed for hardening",
        )
        wt_after = (
            sorted(p.name for p in git_worktrees_dir.iterdir())
            if git_worktrees_dir.exists()
            else None
        )
        scratch_after = (
            sorted(p.name for p in scratch_root.iterdir()) if scratch_root.exists() else None
        )
        assert wt_after == wt_before
        assert scratch_after == scratch_before
        assert preview.action == "PROMOTE"
        assert preview.reserved_spec_id == "FEAT-001"
        assert preview.decision_sha
        assert [eff["effect_key"] for eff in preview.outbox_effects] == [
            "01_experiment_report",
            "02_spike_evidence",
            "99_spec_proposal",
        ]
        # Non-mutating check
        assert list(paths.experiments_docs_dir.iterdir()) == []
        with pytest.raises(SpecNotFoundError):
            spec_store.get_spec("FEAT-001")

        # 3. `decide --action promote` materializes companions + seeded Spec + RESEARCH_CLOSED
        res = engine.research_lane.decide(
            spike.id,
            action="promote",
            target_kind=SpecKind.FEAT,
            expected_revision=preview.active_revision,
            expected_decision_sha=preview.decision_sha,
            reason="Verified gain; promote verified seed for hardening",
            actor="alice",
        )
        assert res.status == "applied"
        assert res.created_spec_id == "FEAT-001"
        assert res.run_phase == RunPhase.RESEARCH_CLOSED.value

        # Source SPIKE archived as CLOSED (never MERGED) with single research.decided event
        closed_spike = spec_store.get_spec(spike.id)
        assert closed_spike.archived is True
        assert closed_spike.status == SpecStatus.CLOSED
        decided_events = [
            e
            for e in store.list_events_by_types(["research.decided"], run_ids=[att.run_id])
            if e.payload.get("decision_sha") == preview.decision_sha
        ]
        assert len(decided_events) == 1

        # Experiment report records `PROMOTED -> FEAT-001`
        exp_files = list(paths.experiments_docs_dir.glob(f"*-{spike.id}-*.md"))
        assert len(exp_files) == 1
        assert "PROMOTED -> FEAT-001" in exp_files[0].read_text(encoding="utf-8")

        # Seeded delivery Spec has `review_required`, `spec_review: true`, `spec_approved: false`,
        # `seed_binding` hashed into `compute_spec_sha()`, and companion `spike-evidence.md`
        seeded_spec = spec_store.get_spec("FEAT-001")
        assert seeded_spec.status == SpecStatus.REVIEW_REQUIRED
        assert seeded_spec.spec_review is True
        assert seeded_spec.spec_approved is False
        assert seeded_spec.provenance_from == spike.id
        assert seeded_spec.seed_binding is not None
        assert seeded_spec.seed_binding.base_oid == original_base_oid
        assert "## Hardening Checklist" in seeded_spec.body_markdown
        mutated_binding = seeded_spec.seed_binding.model_copy(update={"seed_patch_sha": DIGEST_B})
        assert compute_spec_sha(seeded_spec) != compute_spec_sha(
            seeded_spec.model_copy(update={"seed_binding": mutated_binding})
        )
        ev_path = resolve_companion_evidence_path(seeded_spec, spec_store)
        assert ev_path.is_file()
        assert (
            hashlib.sha256(ev_path.read_bytes()).hexdigest()
            == seeded_spec.seed_binding.evidence_sha
        )

        # 4. Prior to approval: NOT admissible!
        assert is_seeded_spec_admissible(seeded_spec, store, project_id="demo") is False
        dispatchable_pre, _ = engine.select_dispatchable_specs(max_slots=5)
        assert all(s.id != "FEAT-001" for s in dispatchable_pre)

        # 5. Tamper checks BEFORE claim (fabricated, pending, cross-ID reuse) -> all fail closed!
        fabricated = seeded_spec.model_copy(
            update={
                "id": "FEAT-901",
                "slug": "fabricated-seed",
                "status": SpecStatus.READY,
                "spec_approved": True,
                "seed_binding": ResearchSeedBinding(
                    source_spec_id=spike.id,
                    source_attempt_id=att.attempt_id,
                    audit_sha=DIGEST_A,
                    base_oid=original_base_oid,
                    seed_patch_sha=DIGEST_B,
                    evidence_sha=DIGEST_B,
                ),
            }
        )
        assert is_seeded_spec_admissible(fabricated, store, project_id="demo") is False

        # Cross-ID seed reuse: copying FEAT-001's exact valid seed_binding onto FEAT-002!
        cross_id = seeded_spec.model_copy(
            update={
                "id": "FEAT-002",
                "slug": "cross-id-reuse",
                "status": SpecStatus.READY,
                "spec_approved": True,
            }
        )
        assert is_seeded_spec_admissible(cross_id, store, project_id="demo") is False

        # Pending reservation (not yet applied): temporarily flip decision status to pending
        store._conn.execute(
            "UPDATE research_decisions SET status = 'pending' WHERE decision_sha = ?",
            (preview.decision_sha,),
        )
        store._conn.commit()
        approved_preview = seeded_spec.model_copy(
            update={"status": SpecStatus.READY, "spec_approved": True}
        )
        assert is_seeded_spec_admissible(approved_preview, store, project_id="demo") is False
        store._conn.execute(
            "UPDATE research_decisions SET status = 'applied' WHERE decision_sha = ?",
            (preview.decision_sha,),
        )
        store._conn.commit()

        # 6. Approve FEAT-001 -> admissible via shared predicate!
        spec_store.approve_spec("FEAT-001")
        ready_seeded = spec_store.get_spec("FEAT-001")
        assert ready_seeded.status == SpecStatus.READY
        assert ready_seeded.spec_approved is True
        assert is_seeded_spec_admissible(ready_seeded, store, project_id="demo") is True

        with pytest.raises(ResearchSeedError, match="Missing verified seed commit"):
            engine.handoff_worktree(ready_seeded, temp_repo, base_sha=original_base_oid)

        # 7. Checkout-time tamper rejections BEFORE first coding turn:
        coding_calls: list[str] = []
        review_requests: list[ReviewRequest] = []

        class _InspectingRunner(MockRunner):
            def run_coding(self, request, lessons, *, stop_event=None):  # type: ignore[override]
                coding_calls.append(request.spec.id)
                # Assert seed patch was ALREADY applied onto worktree before first coding turn!
                algo_content = (request.worktree_path / "app" / "algo.py").read_text(
                    encoding="utf-8"
                )
                assert "SCORE = 2.0" in algo_content
                # Assert base_sha is still original_base_oid!
                assert request.base_sha == original_base_oid
                # Add a hardening comment on top of the imported seed
                (request.worktree_path / "app" / "algo.py").write_text(
                    algo_content + "# hardened in delivery\n", encoding="utf-8"
                )
                return CodingResult(summary="Hardened imported seed", duration_ms=10)

            def run_review(self, request, *, stop_event=None):  # type: ignore[override]
                review_requests.append(request)
                return super().run_review(request, stop_event=stop_event)

        # 7a. Mismatched companion spike-evidence.md bytes fails closed BEFORE coding!
        orig_ev_bytes = ev_path.read_bytes()
        ev_path.write_bytes(orig_ev_bytes + b"\ntampered\n")
        wt_tamper, base_tamper = engine.sandbox.prepare_worktree(
            "FEAT-001-TAMPER-EV", "fc/FEAT-001-tamper-ev", "main"
        )
        with pytest.raises(ResearchSeedError, match="digest mismatch"):
            consume_verified_research_seed(
                spec=ready_seeded,
                store=store,
                spec_store=spec_store,
                sandbox=engine.sandbox,
                worktree_path=wt_tamper,
                base_sha=base_tamper,
                project_id="demo",
                state_dir=paths.state_dir,
            )
        engine.sandbox.cleanup_worktree(wt_tamper)
        ev_path.write_bytes(orig_ev_bytes)

        # 7b. Tampered immutable seed blob fails closed BEFORE coding!
        blob_path = canonical_sealed_blob_path(
            paths.state_dir,
            attempt_id=att.attempt_id,
            blob_sha=ready_seeded.seed_binding.seed_patch_sha,
        )
        orig_blob_bytes = blob_path.read_bytes()
        blob_path.write_bytes(orig_blob_bytes + b"\n# evil\n")
        wt_blob, base_blob = engine.sandbox.prepare_worktree(
            "FEAT-001-TAMPER-BLOB", "fc/FEAT-001-tamper-blob", "main"
        )
        with pytest.raises(ResearchSeedError, match="Tampered sealed seed patch blob"):
            consume_verified_research_seed(
                spec=ready_seeded,
                store=store,
                spec_store=spec_store,
                sandbox=engine.sandbox,
                worktree_path=wt_blob,
                base_sha=base_blob,
                project_id="demo",
                state_dir=paths.state_dir,
            )
        engine.sandbox.cleanup_worktree(wt_blob)
        blob_path.write_bytes(orig_blob_bytes)

        # 7c. Base drift fails closed BEFORE coding (never fuzzy-applies stale patch)!
        wt_drift, _ = engine.sandbox.prepare_worktree("FEAT-001-DRIFT", "fc/FEAT-001-drift", "main")
        with pytest.raises(ResearchSeedError, match="Base drift"):
            consume_verified_research_seed(
                spec=ready_seeded,
                store=store,
                spec_store=spec_store,
                sandbox=engine.sandbox,
                worktree_path=wt_drift,
                base_sha="f" * 40,
                project_id="demo",
                state_dir=paths.state_dir,
            )

        def consume_drift_checkout() -> None:
            consume_verified_research_seed(
                spec=ready_seeded,
                store=store,
                spec_store=spec_store,
                sandbox=engine.sandbox,
                worktree_path=wt_drift,
                base_sha=original_base_oid,
                project_id="demo",
                state_dir=paths.state_dir,
            )

        extra = wt_drift / "unrelated.txt"
        extra.write_text("preserve this", encoding="utf-8")
        for staged in (False, True):
            if staged:
                _git(wt_drift, "add", extra.name)
            with pytest.raises(ResearchSeedError, match="clean worktree"):
                consume_drift_checkout()
            assert extra.read_text(encoding="utf-8") == "preserve this"
            assert _git(wt_drift, "rev-parse", "HEAD") == original_base_oid
        _git(wt_drift, "restore", "--staged", extra.name)
        extra.unlink()
        _git(wt_drift, "checkout", "--detach", "HEAD^")
        assert not _git(wt_drift, "rev-list", f"{original_base_oid}..HEAD")
        with pytest.raises(ResearchSeedError, match="checkout HEAD"):
            consume_drift_checkout()
        engine.sandbox.cleanup_worktree(wt_drift)

        # 8. Normal scheduled execution (`WorkPlanner` -> `claim` -> `prepare_coding_execution`)
        # applies seed commit ONCE, preserves `base_oid` for full-diff review, and pauses/lands!
        inspecting = _InspectingRunner()
        engine.runner = inspecting
        engine.runtime.runner = inspecting
        engine.review_runner = inspecting
        engine.runtime.review_runner = inspecting
        engine.review_orchestrator.runner = inspecting

        dispatchable, _ = engine.select_dispatchable_specs(max_slots=5)
        assert [s.id for s in dispatchable] == ["FEAT-001"]

        # Verify retry/re-invocation does NOT double-apply the seed commit!
        wt_once, base_once = engine.sandbox.prepare_worktree(
            ready_seeded.id, f"fc/{ready_seeded.id}-{ready_seeded.slug}", "main"
        )
        first_consume = consume_verified_research_seed(
            spec=ready_seeded,
            store=store,
            spec_store=spec_store,
            sandbox=engine.sandbox,
            worktree_path=wt_once,
            base_sha=base_once,
            project_id="demo",
            state_dir=paths.state_dir,
        )
        assert first_consume.applied is True
        assert first_consume.already_applied is False
        assert first_consume.base_oid == original_base_oid
        commits_after_first = _git(wt_once, "rev-list", f"{original_base_oid}..HEAD").splitlines()
        assert len(commits_after_first) == 1

        second_consume = consume_verified_research_seed(
            spec=ready_seeded,
            store=store,
            spec_store=spec_store,
            sandbox=engine.sandbox,
            worktree_path=wt_once,
            base_sha=base_once,
            project_id="demo",
            state_dir=paths.state_dir,
        )
        assert second_consume.applied is False
        assert second_consume.already_applied is True
        assert second_consume.seed_commit_sha == first_consume.seed_commit_sha
        commits_after_second = _git(wt_once, "rev-list", f"{original_base_oid}..HEAD").splitlines()
        assert len(commits_after_second) == 1

        # 8a. Amended/tampered branch_commits[0] carrying EXACT valid trailers MUST fail closed!
        (wt_once / "app" / "algo.py").write_text("SCORE = 999.0  # tampered\n", encoding="utf-8")
        _git(wt_once, "add", "app/algo.py")
        _git(wt_once, "commit", "--amend", "--no-edit")
        with pytest.raises(ResearchSeedError, match="sealed tree"):
            consume_verified_research_seed(
                spec=ready_seeded,
                store=store,
                spec_store=spec_store,
                sandbox=engine.sandbox,
                worktree_path=wt_once,
                base_sha=base_once,
                project_id="demo",
                state_dir=paths.state_dir,
            )

        # 8b. Exact tree with substring-spoofed trailer (`SPIKE-0010` vs `SPIKE-001`) MUST fail!
        (wt_once / "app" / "algo.py").write_text("SCORE = 2.0\n", encoding="utf-8")
        _git(wt_once, "add", "app/algo.py")
        spoofed_msg = (
            f"chore(research): spoofed\n\n"
            f"ForgeCruise-Seed-Spec: {ready_seeded.seed_binding.source_spec_id}0\n"
            f"ForgeCruise-Seed-Attempt: {ready_seeded.seed_binding.source_attempt_id}\n"
            f"ForgeCruise-Seed-Audit-SHA: {ready_seeded.seed_binding.audit_sha}\n"
            f"ForgeCruise-Seed-Patch-SHA: {ready_seeded.seed_binding.seed_patch_sha}\n"
            f"ForgeCruise-Seed-Evidence-SHA: {ready_seeded.seed_binding.evidence_sha}\n"
        )
        _git(wt_once, "commit", "--amend", "-m", spoofed_msg)
        with pytest.raises(ResearchSeedError, match="sealed tree"):
            consume_verified_research_seed(
                spec=ready_seeded,
                store=store,
                spec_store=spec_store,
                sandbox=engine.sandbox,
                worktree_path=wt_once,
                base_sha=base_once,
                project_id="demo",
                state_dir=paths.state_dir,
            )

        # Clean that probe branch so `engine.tick` runs a fresh initial checkout end-to-end!
        engine.sandbox.cleanup_worktree(wt_once)
        _git(temp_repo, "branch", "-D", f"fc/{ready_seeded.id}-{ready_seeded.slug}")

        delivery_runs = engine.tick(spec_id="FEAT-001")
        assert len(delivery_runs) == 1
        assert coding_calls == ["FEAT-001"]
        assert review_requests, "Independent Review MUST inspect the seeded delivery diff"
        # Full-diff review base is the original pinned `base_oid`, covering EVERY seed line!
        assert review_requests[0].base_sha == original_base_oid
        assert "+SCORE = 2.0" in review_requests[0].diff_text
        assert "# hardened in delivery" in review_requests[0].diff_text
        assert delivery_runs[0].phase in {RunPhase.MERGED, RunPhase.NEEDS_HUMAN}
        seed_events = store.list_events_by_types(
            ["research.seed_applied"], run_ids=[delivery_runs[0].id]
        )
        assert len(seed_events) == 1
    finally:
        store.close()


def test_research_decision_replay_binds_full_reason_and_rejects_spec_drift(
    tmp_path: Path, temp_repo: Path
) -> None:
    from tests.unit.test_research_lane_and_closeout import _setup_research_env

    engine, spec_store, store, paths, _plan, spike = _setup_research_env(tmp_path, temp_repo)
    with store:
        engine.tick(spec_id=spike.id)
        lane = engine.research_lane
        reason = "r" * 1200 + " additional evidence required /tmp/private/report"
        preview = lane.preview(spike.id, action="defer", reason=reason)
        assert "/tmp/private" not in preview.reason
        assert (
            preview.decision_sha
            != lane.preview(spike.id, action="defer", reason=reason + " changed").decision_sha
        )

        def defer(note: str) -> str:
            return lane.decide(
                spike.id,
                action="defer",
                reason=note,
                expected_revision=preview.active_revision,
                expected_decision_sha=preview.decision_sha,
                actor="alice",
            ).decision_sha

        assert defer(reason) == defer(reason) == preview.decision_sha
        with pytest.raises(ResearchCloseoutError, match="reason"):
            defer(reason + " changed")
        assert len(store.list_research_decisions()) == 1

        promote = lane.preview(spike.id, action="promote", target_kind=SpecKind.FEAT)
        spec_store.save_spec(spike.model_copy(update={"allowed_paths": ["app/"]}))
        with pytest.raises(ResearchCloseoutError, match="spec_sha mismatch"):
            lane.preview(spike.id, action="promote", target_kind=SpecKind.FEAT)
        with pytest.raises(ResearchCloseoutError, match="spec_sha mismatch"):
            lane.decide(
                spike.id,
                action="promote",
                target_kind=SpecKind.FEAT,
                expected_revision=promote.active_revision,
                expected_decision_sha=promote.decision_sha,
                actor="alice",
            )
        assert len(store.list_research_decisions()) == 1
        assert not store.list_research_outbox()
        assert not list(paths.experiments_docs_dir.iterdir())


def test_promote_blocked_on_incomplete_audit_and_stage_two(tmp_path: Path, temp_repo: Path) -> None:
    """Incomplete 0-Lessons audit or stage_two attestation blocks PROMOTE fail-closed."""
    from tests.unit.test_research_lane_and_closeout import _setup_research_env

    engine, _spec_store, store, _paths, _plan, spike = _setup_research_env(tmp_path, temp_repo)
    try:
        # Inject incomplete skeptic pass
        engine.research_lane._evidence_auditor_adapter = MockEvidenceSchemaAdapter(
            skeptic_override={
                "status": "incomplete",
                "agrees_with_verdict": True,
                "recommended_downgrade": "none",
                "summary": "Skeptic incomplete.",
                "challenges": [],
                "incomplete_reason": "context truncated",
            }
        )
        engine.research_lane._evidence_skeptic_adapter = (
            engine.research_lane._evidence_auditor_adapter
        )
        runs = engine.tick(spec_id=spike.id)
        assert runs[0].needs_human_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED
        with pytest.raises(ResearchCloseoutError, match="inadmissible|incomplete"):
            engine.research_lane.preview(spike.id, action="promote", target_kind=SpecKind.FEAT)
    finally:
        store.close()


def test_research_lesson_all_or_none_provenance_budget_and_hygiene(tmp_path: Path) -> None:
    """All-or-none provenance, budgeted applicability_condition, expiry & broad-glob rejection."""
    # 1. All-or-none provenance validation
    with pytest.raises(ValidationError, match="all-or-none"):
        Lesson(
            id="LES-010",
            title="Partial provenance",
            path_globs=["app/algo.py"],
            cue="Cue",
            guidance="Guidance",
            review_after_days=90,
            provenance_spec_id="SPIKE-001",
        )

    # Missing positive review_after_days rejected
    with pytest.raises(ValidationError, match="review_after_days"):
        Lesson(
            id="LES-011",
            title="Missing review_after_days",
            path_globs=["app/algo.py"],
            cue="Cue",
            guidance="Guidance",
            provenance_spec_id="SPIKE-001",
            provenance_audit_sha=DIGEST_A,
            applicability_condition="When optimizing app/algo.py",
        )

    # Broad/global globs rejected
    for bad_glob in ("**", "*", ".", "./", "/*", "*.py", "**/*.py"):
        with pytest.raises(ValidationError, match="anchored non-global"):
            Lesson(
                id="LES-012",
                title="Broad glob",
                path_globs=[bad_glob],
                cue="Cue",
                guidance="Guidance",
                review_after_days=90,
                provenance_spec_id="SPIKE-001",
                provenance_audit_sha=DIGEST_A,
                applicability_condition="When optimizing algo",
            )

    # 2. Legacy YAML byte stability & applicability_condition byte budgeting
    lessons_dir = tmp_path / "specs" / "lessons"
    lesson_store = FilesystemLessonStore(lessons_dir)
    legacy = Lesson(
        id="LES-001",
        title="Legacy rule",
        status=LessonStatus.ACTIVE,
        path_globs=["app/**"],
        cue="Editing app",
        guidance="Keep pure.",
        created_at="2026-12-01T00:00:00Z",
    )
    lesson_store.save_lesson(legacy)
    legacy_yaml = (lessons_dir / "LES-001.yaml").read_text(encoding="utf-8")
    assert "provenance_spec_id" not in legacy_yaml
    assert "provenance_audit_sha" not in legacy_yaml
    assert "applicability_condition" not in legacy_yaml

    fake_pat = "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz1234"
    res_lesson = Lesson(
        id="LES-002",
        title="Avoid falsified cache bypass",
        status=LessonStatus.ACTIVE,
        path_globs=["app/algo.py"],
        cue="Modifying app/algo.py",
        guidance="Do not remove write-through lock.",
        counterexample="Latency spiked 3x in SPIKE-001.",
        created_at="2026-12-01T00:00:00Z",
        review_after_days=90,
        provenance_spec_id="SPIKE-001",
        provenance_audit_sha=DIGEST_A,
        applicability_condition=(f"Applies when considering lock-free cache writes ({fake_pat})"),
    )
    redacted_res = redact_lesson(res_lesson)
    assert fake_pat not in (redacted_res.applicability_condition or "")
    clean_res = res_lesson.model_copy(
        update={"applicability_condition": "Applies when considering lock-free cache writes."}
    )
    lesson_store.save_lesson(clean_res)

    block = render_lesson_prompt_block(clean_res)
    assert "- Applicability: Applies when considering lock-free cache writes." in block
    block_bytes = len(block.encode("utf-8"))
    # Budget tight enough to exclude clean_res when applicability_condition pushes it over
    tight_budget = block_bytes - 5
    assert select_lessons_within_budget([clean_res], max_lessons=5, max_bytes=tight_budget) == []
    # Health summary prompt_bytes matches exact rendered UTF-8 bytes
    health = compute_lesson_health(lessons=[clean_res], runs=[], project_id="demo")
    assert health[0].prompt_bytes == block_bytes

    # 3. LessonInjector pre-ranking hygiene:
    injector = LessonInjector(lesson_store, policy=LessonPolicyConfig(max_injected_lessons=5))
    matching_spec = SpecContract(
        id="FEAT-100",
        slug="algo-work",
        title="Algo work",
        kind=SpecKind.FEAT,
        target_branch="main",
        allowed_paths=["app/algo.py"],
    )
    empty_scope_spec = SpecContract(
        id="FEAT-101",
        slug="no-scope",
        title="No scope",
        kind=SpecKind.FEAT,
        target_branch="main",
        allowed_paths=[],
    )

    # Exact expiry boundary (day 90 inclusive -> included; day 90 + 1s -> excluded!)
    exact_boundary = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC) + timedelta(days=90)
    selected_on_boundary = injector.select_for_coding(matching_spec, now_utc=exact_boundary)
    assert any(item.id == "LES-002" for item in selected_on_boundary)

    expired_now = exact_boundary + timedelta(seconds=1)
    selected_expired = injector.select_for_coding(matching_spec, now_utc=expired_now)
    assert all(item.id != "LES-002" for item in selected_expired)

    # Empty allowed_paths & no changed_files -> NO match-all fallback for research lessons!
    selected_empty_scope = injector.select_for_coding(empty_scope_spec, now_utc=exact_boundary)
    assert all(item.id != "LES-002" for item in selected_empty_scope)
    assert any(item.id == "LES-001" for item in selected_empty_scope)

    # Malformed date & superseded_by != None rejected cleanly before ranking!
    malformed_date_lesson = clean_res.model_copy(
        update={"id": "LES-003", "created_at": "not-a-valid-date"}
    )
    superseded_lesson = clean_res.model_copy(update={"id": "LES-004", "superseded_by": "LES-002"})
    lesson_store.save_lesson(malformed_date_lesson)
    lesson_store.save_lesson(superseded_lesson)
    selected_hygiene = injector.select_for_coding(matching_spec, now_utc=exact_boundary)
    selected_ids = {item.id for item in selected_hygiene}
    assert "LES-002" in selected_ids
    assert "LES-003" not in selected_ids
    assert "LES-004" not in selected_ids


def test_falsified_drop_distills_candidate_lesson_idempotently_while_inconclusive_skips(
    tmp_path: Path, temp_repo: Path
) -> None:
    """Falsified DROP distills candidate Lesson via outbox+proposal_writer; inconclusive skips."""
    from tests.unit.test_research_lane_and_closeout import _setup_research_env

    # 1. Confirmed `falsified` DROP -> creates candidate LES-001 via outbox (review_after_days=90)
    engine, _spec_store, store, paths, _plan, spike = _setup_research_env(tmp_path, temp_repo)
    try:
        # Set falsifier_threshold=2.0 so effect=1.0 triggers deterministic `falsified`!
        falsified_plan = ReplayEvaluationPlan(
            plan_id="plan-falsified",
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
            falsifier_threshold=2.0,
        )
        updated_contract = spike.research.model_copy(  # type: ignore[union-attr]
            update={
                "task": spike.research.task.model_copy(  # type: ignore[union-attr]
                    update={"evaluation_plan_sha": falsified_plan.compute_seal_sha()}
                )
            }
        )
        spike_f = spike.model_copy(update={"research": updated_contract})
        engine.spec_store.save_spec(spike_f)
        engine.research_lane._evaluation_plans[spike_f.id] = falsified_plan

        runs = engine.tick(spec_id=spike_f.id)
        assert runs[0].needs_human_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED
        att = store.get_latest_research_attempt(spike_f.id, project_id="demo")
        assert att is not None
        assert json.loads(att.verdict_json or "{}")["finding"] == "falsified"

        prev = engine.research_lane.preview(spike_f.id, action="drop", reason="Falsifier triggered")
        assert prev.reserved_lesson_id == "LES-001"
        effect_keys = [e["effect_key"] for e in prev.outbox_effects]
        assert any(k.startswith(f"05_research_lesson:{att.audit_sha[:16]}") for k in effect_keys)

        res = engine.research_lane.decide(
            spike_f.id,
            action="drop",
            expected_revision=prev.active_revision,
            expected_decision_sha=prev.decision_sha,
            reason="Falsifier triggered",
            actor="alice",
        )
        assert res.created_lesson_id == "LES-001"
        assert res.run_phase == RunPhase.RESEARCH_CLOSED.value

        lesson_file = paths.resolved_lessons_dir() / "LES-001.yaml"
        assert lesson_file.is_file()
        parsed_lesson = Lesson.model_validate(
            yaml.safe_load(lesson_file.read_text(encoding="utf-8"))
        )
        assert parsed_lesson.status == LessonStatus.CANDIDATE
        assert parsed_lesson.review_after_days == 90
        assert parsed_lesson.provenance_spec_id == spike_f.id
        assert parsed_lesson.provenance_audit_sha == att.audit_sha
        assert parsed_lesson.applicability_condition is not None
        assert parsed_lesson.path_globs == ["app/algo.py"]

        # Crash-idempotent replay creates ZERO duplicate lessons!
        replay = engine.research_lane.decide(
            spike_f.id,
            action="drop",
            expected_revision=prev.active_revision,
            expected_decision_sha=prev.decision_sha,
            reason="Falsifier triggered",
            actor="alice",
        )
        assert replay.created_lesson_id == "LES-001"
        assert len(list(paths.resolved_lessons_dir().glob("LES-*.yaml"))) == 1
    finally:
        store.close()

    # 2. `inconclusive` DROP creates ZERO lessons!
    tmp_inc = tmp_path / "inc"
    tmp_inc.mkdir()
    repo_inc = tmp_inc / "repo"
    repo_inc.mkdir()
    _git(repo_inc, "init", "-b", "main")
    _git(repo_inc, "config", "user.email", "test@example.com")
    _git(repo_inc, "config", "user.name", "Test")
    (repo_inc / "README.md").write_text("hi\n", encoding="utf-8")
    _git(repo_inc, "add", "README.md")
    _git(repo_inc, "commit", "-m", "init")
    from forgecruise.config import ProjectConfig, save_config

    save_config(repo_inc, ProjectConfig(project_name="demo", default_branch="main"))
    engine_inc, _ss2, store_inc, paths_inc, _pl2, spike_inc = _setup_research_env(tmp_inc, repo_inc)
    try:
        # High min_effect=10.0 so effect=1.0 -> deterministic `inconclusive`
        inc_plan = ReplayEvaluationPlan(
            plan_id="plan-inc",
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
            min_effect=10.0,
        )
        upd_c = spike_inc.research.model_copy(  # type: ignore[union-attr]
            update={
                "task": spike_inc.research.task.model_copy(  # type: ignore[union-attr]
                    update={"evaluation_plan_sha": inc_plan.compute_seal_sha()}
                )
            }
        )
        spike_i = spike_inc.model_copy(update={"research": upd_c})
        engine_inc.spec_store.save_spec(spike_i)
        engine_inc.research_lane._evaluation_plans[spike_i.id] = inc_plan

        runs_i = engine_inc.tick(spec_id=spike_i.id)
        assert runs_i[0].needs_human_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED
        prev_i = engine_inc.research_lane.preview(spike_i.id, action="drop", reason="Inconclusive")
        assert prev_i.reserved_lesson_id is None
        res_i = engine_inc.research_lane.decide(
            spike_i.id,
            action="drop",
            expected_revision=prev_i.active_revision,
            expected_decision_sha=prev_i.decision_sha,
            reason="Inconclusive",
            actor="alice",
        )
        assert res_i.created_lesson_id is None
        assert not paths_inc.resolved_lessons_dir().exists() or (
            list(paths_inc.resolved_lessons_dir().glob("LES-*.yaml")) == []
        )
    finally:
        store_inc.close()


def test_reserved_lesson_rejects_symlink_before_writer_setup(tmp_path: Path) -> None:
    from forgecruise.ops.proposal_writer import (
        SpecProposalConflictError,
        apply_reserved_candidate_lesson,
    )

    outside = tmp_path / "outside"
    outside.mkdir()
    link = tmp_path / "linked"
    link.symlink_to(outside, target_is_directory=True)
    lessons_dir = link / "specs" / "lessons"
    rendered = b"id: LES-001\n"
    with pytest.raises(SpecProposalConflictError, match="symlink"):
        apply_reserved_candidate_lesson(
            lessons_dir,
            state_dir=tmp_path / "state",
            reserved_lesson_id="LES-001",
            dest_file=lessons_dir / "LES-001.yaml",
            rendered_bytes=rendered,
            expected_digest=hashlib.sha256(rendered).hexdigest(),
        )
    assert not list(outside.iterdir())


def test_apply_reserved_candidate_lesson_acquires_lessons_dir_flock(tmp_path: Path) -> None:
    """`apply_reserved_candidate_lesson` synchronizes on `flock(lessons_dir)` as well as lock."""
    import fcntl
    import os
    import threading
    import time

    from forgecruise.ops.proposal_writer import (
        apply_reserved_candidate_lesson,
        prepare_reserved_candidate_lesson,
    )

    lessons_dir = tmp_path / "specs" / "lessons"
    lessons_dir.mkdir(parents=True)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)

    prepared = prepare_reserved_candidate_lesson(
        lessons_dir,
        reserved_lesson_id="LES-001",
        title="Scoped negative lesson",
        applies_to_kinds=[SpecKind.FEAT],
        path_globs=["app/algo.py"],
        cue="Editing app/algo.py",
        guidance="Do not bypass lock.",
        counterexample="Falsified in SPIKE-001.",
        created_at="2026-12-30T00:00:00Z",
        review_after_days=90,
        provenance_spec_id="SPIKE-001",
        provenance_audit_sha=DIGEST_A,
        applicability_condition="When modifying app/algo.py locking",
    )

    # Hold exclusive flock(lessons_dir) on a separate FD (simulating FilesystemLessonStore)
    dir_fd = os.open(lessons_dir, os.O_RDONLY)
    fcntl.flock(dir_fd, fcntl.LOCK_EX)
    finished = threading.Event()
    written_results: list[tuple[Path, bool]] = []
    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            res = apply_reserved_candidate_lesson(
                lessons_dir,
                state_dir=state_dir,
                reserved_lesson_id="LES-001",
                dest_file=prepared.dest_file,
                rendered_bytes=prepared.rendered_bytes,
                expected_digest=prepared.digest,
            )
            written_results.append(res)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            finished.set()

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    try:
        # While lessons_dir flock is held, apply_reserved_candidate_lesson MUST wait (not write!)
        time.sleep(0.15)
        assert not errors
        assert not finished.is_set()
        assert not (lessons_dir / "LES-001.yaml").exists()
    finally:
        fcntl.flock(dir_fd, fcntl.LOCK_UN)
        os.close(dir_fd)

    thread.join(timeout=5.0)
    assert finished.is_set()
    assert not errors
    assert written_results == [(lessons_dir / "LES-001.yaml", True)]
    assert (lessons_dir / "LES-001.yaml").is_file()
