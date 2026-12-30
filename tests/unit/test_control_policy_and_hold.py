"""Unit tests for FEAT-078: ControlPolicyConfig, pause_digest, SQLite v8 spec_controls, and hold."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from forgecruise.config import (
    ApprovalPolicyConfig,
    ControlPolicyConfig,
    ProjectConfig,
    authorize_control_actor,
)
from forgecruise.models import (
    BoundaryNonWaivableReason,
    ControlIntentKind,
    ControlIntentStatus,
    NeedsHumanGate,
    PathBoundaryCheck,
    RunPhase,
    RunRecord,
    compute_boundary_pause_digest,
)
from forgecruise.projections import project_spec_views
from forgecruise.specs import SpecContract, SpecKind, SpecStatus
from forgecruise.store import RuntimeStore
from pydantic import ValidationError


def test_control_policy_config_validation_and_authorize_control_actor() -> None:
    with pytest.raises(ValidationError):
        ControlPolicyConfig.model_validate({"unknown_key": True})

    with pytest.raises(ValidationError):
        ControlPolicyConfig(boundary_approvers=["   "])

    with pytest.raises(ValidationError):
        ControlPolicyConfig(hold_operators=["alice\nbob"])

    # Null defaults strip cleanly and deduplicate case-insensitively.
    cp = ControlPolicyConfig.model_validate(
        {
            "boundary_approvers": ["Alice", "alice", "Bob"],
            "hold_operators": None,
            "profile_escalators": ["ops-lead"],
            "require_actor": None,
        }
    )
    assert cp.boundary_approvers == ["Alice", "Bob"]
    assert cp.hold_operators == []
    assert cp.profile_escalators == ["ops-lead"]
    assert cp.require_actor is False

    # Default config (empty allowlists, require_actor=False): local operator allowed; bots rejected.
    default_cfg = ProjectConfig(
        approval_policy=ApprovalPolicyConfig(
            authorized_approvers=["pr-only-reviewer"],
            ignore_bot_approvers=False,
            bot_accounts=["fc-bot", "app/ci-helper"],
        )
    )
    assert authorize_control_actor(default_cfg, ControlIntentKind.APPROVE_BOUNDARY, None) is None
    assert authorize_control_actor(default_cfg, "hold", "local-ops") == "local-ops"
    bot_actors = (
        "fc-bot",
        "fc-bot[bot]",
        "FC-BOT",
        "ci-helper",
        "ci-helper[bot]",
        "app/ci-helper",
    )
    for bot_actor in bot_actors:
        with pytest.raises(ValueError, match="bot_accounts"):
            authorize_control_actor(default_cfg, ControlIntentKind.HOLD, bot_actor)

    # require_actor=True with empty allowlist fails closed (never reuses authorized_approvers).
    strict_empty_cfg = ProjectConfig(
        approval_policy=ApprovalPolicyConfig(authorized_approvers=["alice"]),
        control_policy=ControlPolicyConfig(require_actor=True),
    )
    with pytest.raises(ValueError, match="require_actor is true"):
        authorize_control_actor(strict_empty_cfg, ControlIntentKind.APPROVE_BOUNDARY, "alice")
    with pytest.raises(ValueError, match="require_actor is true"):
        authorize_control_actor(strict_empty_cfg, ControlIntentKind.HOLD, None)
    with pytest.raises(ValueError, match="require_actor is true"):
        authorize_control_actor(strict_empty_cfg, "escalate_profile", "alice")

    # Per-action allowlists are strictly isolated from each other and from PR authorized_approvers.
    scoped_cfg = ProjectConfig(
        approval_policy=ApprovalPolicyConfig(
            authorized_approvers=["pr-reviewer"],
            bot_accounts=["fc-bot"],
        ),
        control_policy=ControlPolicyConfig(
            boundary_approvers=["Alice", "fc-bot"],
            hold_operators=["ops-oncall"],
            profile_escalators=["sec-lead"],
        ),
    )
    assert (
        authorize_control_actor(scoped_cfg, ControlIntentKind.APPROVE_BOUNDARY, "alice") == "alice"
    )
    assert authorize_control_actor(scoped_cfg, ControlIntentKind.HOLD, "OPS-ONCALL") == "OPS-ONCALL"
    assert (
        authorize_control_actor(scoped_cfg, ControlIntentKind.UNHOLD, "ops-oncall") == "ops-oncall"
    )
    assert authorize_control_actor(scoped_cfg, "escalate-profile", "sec-lead") == "sec-lead"

    # Bot listed in boundary_approvers is STILL rejected.
    with pytest.raises(ValueError, match="bot_accounts"):
        authorize_control_actor(scoped_cfg, ControlIntentKind.APPROVE_BOUNDARY, "fc-bot")
    with pytest.raises(ValueError, match="bot_accounts"):
        authorize_control_actor(scoped_cfg, ControlIntentKind.APPROVE_BOUNDARY, "fc-bot[bot]")

    # Missing actor or cross-action / PR-only actor is rejected.
    with pytest.raises(ValueError, match="requires --actor"):
        authorize_control_actor(scoped_cfg, ControlIntentKind.APPROVE_BOUNDARY, None)
    with pytest.raises(ValueError, match="not authorized"):
        authorize_control_actor(scoped_cfg, ControlIntentKind.APPROVE_BOUNDARY, "pr-reviewer")
    with pytest.raises(ValueError, match="not authorized"):
        authorize_control_actor(scoped_cfg, ControlIntentKind.HOLD, "alice")
    with pytest.raises(ValueError, match="Unsupported control action"):
        authorize_control_actor(scoped_cfg, "unknown_action", "alice")


def test_pause_digest_covers_over_20_paths_pre_pr_and_nonwaivable() -> None:
    base_sha = "1" * 40
    head_sha = "2" * 40
    paths_a = [f"pkg/file_{i:02d}.py" for i in range(25)]
    paths_b = [*paths_a[:-1], "pkg/file_99.py"]

    run_pre_pr_a = RunRecord(
        id="run-010",
        spec_id="FEAT-078",
        phase=RunPhase.NEEDS_HUMAN,
        branch_name="fc/FEAT-078-test",
        target_branch="main",
        base_sha=base_sha,
        head_sha=head_sha,
        pr_number=None,
        needs_human_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
        pause_revision=1,
        boundary_check=PathBoundaryCheck(
            passed=False,
            changed_files=paths_a,
            outside_allowed=paths_a,
            reason="outside allowed",
        ),
    )
    run_pre_pr_b = run_pre_pr_a.model_copy(
        update={
            "boundary_check": PathBoundaryCheck(
                passed=False,
                changed_files=paths_b,
                outside_allowed=paths_b,
                reason="outside allowed",
            )
        }
    )
    digest_a = compute_boundary_pause_digest(run_pre_pr_a)
    digest_b = compute_boundary_pause_digest(run_pre_pr_b)
    assert digest_a is not None and digest_a.startswith("sha256:") and len(digest_a) == 71
    assert digest_b is not None and digest_b.startswith("sha256:") and len(digest_b) == 71
    assert digest_a != digest_b

    # Same digest whether pre-PR or post-PR (pr_number does not break determinism).
    run_post_pr_a = run_pre_pr_a.model_copy(update={"pr_number": 99})
    assert compute_boundary_pause_digest(run_post_pr_a) == digest_a

    # Projection truncates display list to 20 items, yet surfaces full-path pause_digest.
    spec = SpecContract(
        id="FEAT-078",
        slug="test",
        title="Test",
        kind=SpecKind.FEAT,
        status=SpecStatus.READY,
        spec_approved=True,
    )
    view_a = project_spec_views(
        [spec],
        latest_runs_by_spec={"FEAT-078": run_pre_pr_a},
        run_counts_by_spec={"FEAT-078": 1},
        spec_updated_by_id={},
    )[0]
    view_b = project_spec_views(
        [spec],
        latest_runs_by_spec={"FEAT-078": run_pre_pr_b},
        run_counts_by_spec={"FEAT-078": 1},
        spec_updated_by_id={},
    )[0]
    assert view_a.boundary_pause is not None and view_b.boundary_pause is not None
    assert len(view_a.boundary_pause.offending_paths) == 20
    assert view_a.boundary_pause.offending_paths == view_b.boundary_pause.offending_paths
    assert view_a.boundary_pause.offending_count == 25
    assert view_a.boundary_pause.pause_digest == digest_a
    assert view_b.boundary_pause.pause_digest == digest_b
    assert view_a.boundary_pause.pause_digest != view_b.boundary_pause.pause_digest

    # Non-waivable or missing base_sha/boundary_check yields pause_digest=None.
    nonwaivable_run = run_pre_pr_a.model_copy(
        update={
            "boundary_check": PathBoundaryCheck(
                passed=False,
                changed_files=["pkg/a.py"],
                outside_allowed=["pkg/a.py"],
                nonwaivable_reasons=[BoundaryNonWaivableReason.SYMLINK_ESCAPE],
                reason="symlink",
            )
        }
    )
    assert compute_boundary_pause_digest(nonwaivable_run) is None
    assert compute_boundary_pause_digest(run_pre_pr_a.model_copy(update={"base_sha": None})) is None
    assert (
        compute_boundary_pause_digest(run_pre_pr_a.model_copy(update={"boundary_check": None}))
        is None
    )


def test_reserve_merge_rechecks_pending_and_applied_controls(runtime_store: RuntimeStore) -> None:
    store = runtime_store
    run = store.create_run(
        RunRecord(
            id="run-100",
            spec_id="FIX-100",
            phase=RunPhase.VERIFYING,
            branch_name="fc/fix",
            target_branch="main",
        )
    )
    for kind in (ControlIntentKind.HOLD, ControlIntentKind.SET_VERIFY_PROFILE):
        intent = store.enqueue_intent(kind=kind, spec_id=run.spec_id)
        assert store.reserve_merge(run, expected_profile=None) is None
        store.complete_intent(intent.id, status=ControlIntentStatus.FAILED, error="withdrawn")
    store.apply_spec_hold(spec_id=run.spec_id, held=True, reason="freeze", actor="ops")
    assert store.reserve_merge(run, expected_profile=None) is None
    store.apply_spec_hold(spec_id=run.spec_id, held=False, reason=None, actor="ops")
    store.apply_spec_verify_profile(
        spec_id=run.spec_id,
        profile_name="strict",
        validator=lambda _: (None, 0, 1, True),
        actor="ops",
    )
    assert store.reserve_merge(run, expected_profile=None) is None
    assert store.get_run(run.id).phase == RunPhase.VERIFYING
    reserved = store.reserve_merge(run, expected_profile="strict")
    assert reserved and reserved.phase == RunPhase.MERGING
    with pytest.raises(ValueError, match="while merging"):
        store.apply_spec_hold(spec_id=run.spec_id, held=True, reason="too late")
    with pytest.raises(ValueError, match="while merging"):
        store.apply_spec_verify_profile(
            spec_id=run.spec_id, profile_name="higher", validator=lambda _: ("strict", 1, 2, True)
        )


def test_store_spec_controls_hold_preserves_forced_profile_and_request_id_replay(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "runtime.db"
    with RuntimeStore(db_path) as store:
        # Seed forced_verify_profile directly in spec_controls to verify hold/merge preserves it.
        store._conn.execute(  # noqa: SLF001
            """
            INSERT INTO spec_controls (
                spec_id, held, hold_reason, held_by, forced_verify_profile, updated_at
            ) VALUES ('FEAT-078', 0, NULL, NULL, 'full-suite', '2026-12-30T00:00:00Z')
            """
        )

        controls, intent, event = store.apply_spec_hold(
            spec_id="FEAT-078",
            held=True,
            reason="release freeze",
            actor="ops-alice",
            request_id="req-hold-1",
        )
        assert controls.held is True
        assert controls.hold_reason == "release freeze"
        assert controls.held_by == "ops-alice"
        assert controls.forced_verify_profile == "full-suite"
        assert intent is not None and intent.status == ControlIntentStatus.APPLIED
        assert event is not None and event.event_type == "run.held"

        # Unhold clears hold fields while preserving forced_verify_profile.
        unheld, unhold_intent, unhold_event = store.apply_spec_hold(
            spec_id="FEAT-078",
            held=False,
            actor="ops-bob",
            request_id="req-unhold-1",
        )
        assert unheld.held is False
        assert unheld.hold_reason is None
        assert unheld.held_by is None
        assert unheld.forced_verify_profile == "full-suite"
        assert unhold_intent is not None and unhold_intent.status == ControlIntentStatus.APPLIED
        assert unhold_event is not None and unhold_event.event_type == "run.unheld"

        # Replaying req-hold-1 does NOT re-hold the spec or emit a duplicate event!
        replayed_controls, replayed_intent, replayed_ev = store.apply_spec_hold(
            spec_id="FEAT-078",
            held=True,
            reason="release freeze",
            actor="ops-alice",
            request_id="req-hold-1",
        )
        assert replayed_controls.held is False
        assert replayed_intent is not None and replayed_intent.id == intent.id
        assert replayed_ev is None

        # Failed intent with request_id is NEVER resurrected on retry.
        failed_intent = store.enqueue_intent(
            kind=ControlIntentKind.APPROVE_BOUNDARY,
            spec_id="FEAT-078",
            payload={"run_id": "run-001"},
            request_id="req-fail-1",
            actor="alice",
        )
        store.complete_intent(
            failed_intent.id,
            status=ControlIntentStatus.FAILED,
            error="expired",
        )
        replayed_failed = store.enqueue_intent(
            kind=ControlIntentKind.APPROVE_BOUNDARY,
            spec_id="FEAT-078",
            payload={"run_id": "run-001"},
            request_id="req-fail-1",
            actor="alice",
        )
        assert replayed_failed.id == failed_intent.id
        assert replayed_failed.status == ControlIntentStatus.FAILED
        assert replayed_failed.error == "expired"

        # Transitioning a run to MERGED atomically clears hold while keeping forced_verify_profile.
        store.apply_spec_hold(
            spec_id="FEAT-078",
            held=True,
            reason="freeze before external merge",
            actor="ops-alice",
        )
        assert store.get_spec_controls("FEAT-078").held is True
        run = store.create_run(
            RunRecord(
                id="run-001",
                spec_id="FEAT-078",
                phase=RunPhase.NEEDS_HUMAN,
                branch_name="fc/FEAT-078-test",
                target_branch="main",
            )
        )
        store.update_run(run.model_copy(update={"phase": RunPhase.MERGED, "merge_sha": "a" * 40}))
        after_merge = store.get_spec_controls("FEAT-078")
        assert after_merge.held is False
        assert after_merge.hold_reason is None
        assert after_merge.held_by is None
        assert after_merge.forced_verify_profile == "full-suite"

        # Unique partial index enforces uniqueness on non-NULL request_id at SQLite level.
        with pytest.raises(sqlite3.IntegrityError):
            store._conn.execute(  # noqa: SLF001
                """
                INSERT INTO control_intents (
                    kind, spec_id, payload_json, status, created_at, request_id
                ) VALUES ('hold', 'FEAT-078', '{}', 'pending', '2026-12-30T00:00:00Z', 'req-hold-1')
                """
            )


def test_direct_hold_unhold_supersedes_stale_pending_intents_and_applies_pending_request_id(
    temp_repo: Path,
    runtime_store: RuntimeStore,
) -> None:
    """Direct hold/unhold supersedes stale PENDING intents and applies matching PENDING request."""
    from forgecruise.config import load_config
    from forgecruise.engine.workflow import WorkflowEngine
    from forgecruise.hosts.local import LocalGitAdapter
    from forgecruise.runners.mock import MockRunner
    from forgecruise.scheduler import ConcurrentScheduler
    from forgecruise.specs import FilesystemSpecStore
    from forgecruise.workspace import GitWorktreeSandbox

    cfg = load_config(temp_repo).model_copy(
        update={"default_verify_cmd": "true", "protected_branches": ["main"]}
    )
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec_store.ensure_dirs()
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths),
        runner=MockRunner(),
        host=LocalGitAdapter(temp_repo, runtime_store),
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="direct-supersede",
        title="Direct hold supersede",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    # 1. Stale PENDING UNHOLD left by a stopped daemon is superseded by direct hold_spec().
    stale_unhold = runtime_store.enqueue_intent(
        kind=ControlIntentKind.UNHOLD,
        spec_id=spec.id,
        payload={},
        request_id="req-stale-unhold",
    )
    controls = engine.hold_spec(spec.id, reason="direct freeze")
    assert controls.held is True
    stale_unhold_after = runtime_store.get_intent(stale_unhold.id)
    assert stale_unhold_after is not None
    assert stale_unhold_after.status == ControlIntentStatus.FAILED
    assert "superseded_by_direct_control" in (stale_unhold_after.error or "")

    # Next scheduler cycle must NOT clear the direct hold.
    ConcurrentScheduler(engine, interval=0.05).run_forever(max_cycles=1)
    assert runtime_store.get_spec_controls(spec.id).held is True

    # 2. Stale PENDING HOLD left by a stopped daemon is superseded by direct unhold_spec().
    stale_hold = runtime_store.enqueue_intent(
        kind=ControlIntentKind.HOLD,
        spec_id=spec.id,
        payload={"reason": "stale freeze"},
        request_id="req-stale-hold",
    )
    unheld = engine.unhold_spec(spec.id)
    assert unheld.held is False
    assert runtime_store.has_pending_control_intent(spec.id, (ControlIntentKind.HOLD,)) is False
    stale_hold_after = runtime_store.get_intent(stale_hold.id)
    assert stale_hold_after is not None
    assert stale_hold_after.status == ControlIntentStatus.FAILED
    assert "superseded_by_direct_control" in (stale_hold_after.error or "")

    ConcurrentScheduler(engine, interval=0.05).run_forever(max_cycles=1)
    assert runtime_store.get_spec_controls(spec.id).held is False

    # 3. Retrying direct hold/unhold with a request_id whose intent is still PENDING applies it!
    pending_hold = runtime_store.enqueue_intent(
        kind=ControlIntentKind.HOLD,
        spec_id=spec.id,
        payload={"reason": "queued before stop"},
        request_id="req-pending-hold",
    )
    applied_hold_controls = engine.hold_spec(
        spec.id, reason="queued before stop", request_id="req-pending-hold"
    )
    assert applied_hold_controls.held is True
    assert applied_hold_controls.hold_reason == "queued before stop"
    pending_hold_after = runtime_store.get_intent(pending_hold.id)
    assert pending_hold_after is not None
    assert pending_hold_after.status == ControlIntentStatus.APPLIED

    pending_unhold = runtime_store.enqueue_intent(
        kind=ControlIntentKind.UNHOLD,
        spec_id=spec.id,
        payload={},
        request_id="req-pending-unhold",
    )
    newer = runtime_store.enqueue_intent(
        kind=ControlIntentKind.HOLD,
        spec_id=spec.id,
        payload={"reason": "new freeze"},
        request_id="req-new",
        actor="original",
    )
    applied_unhold_controls = engine.unhold_spec(spec.id, request_id="req-pending-unhold")
    assert runtime_store.has_pending_control_intent(spec.id, (ControlIntentKind.HOLD,))
    assert applied_unhold_controls.held is False
    pending_unhold_after = runtime_store.get_intent(pending_unhold.id)
    assert pending_unhold_after is not None
    assert pending_unhold_after.status == ControlIntentStatus.APPLIED

    replay = engine.hold_spec(spec.id, reason="retry", request_id=newer.request_id, actor="retry")
    assert replay.held_by == "original" and replay.hold_reason == "new freeze"

    for key in ("expected_run_id", "head_sha", "project_id"):
        stale = runtime_store.enqueue_intent(
            kind=ControlIntentKind.UNHOLD, spec_id=spec.id, payload={key: "stale"}, request_id=key
        )
        with pytest.raises(ValueError, match=key):
            engine.unhold_spec(spec.id, request_id=key)
        assert runtime_store.get_spec_controls(spec.id).held
        failed = runtime_store.get_intent(stale.id)
        assert failed and failed.status == ControlIntentStatus.FAILED

    runtime_store.enqueue_intent(
        kind=ControlIntentKind.UNHOLD, spec_id=spec.id, request_id="anonymous"
    )
    cfg.control_policy = ControlPolicyConfig(require_actor=True)
    with pytest.raises(ValueError, match="actor"):
        engine.unhold_spec(spec.id, request_id="anonymous", actor="ops")
    assert runtime_store.get_spec_controls(spec.id).held
    cfg.control_policy = ControlPolicyConfig()

    # 4. Direct retry of PENDING HOLD after spec already merged marks it FAILED (already_merged).
    run = runtime_store.create_run(
        RunRecord(
            id="run-099",
            spec_id=spec.id,
            phase=RunPhase.MERGED,
            branch_name=f"fc/{spec.id}-direct-supersede",
            target_branch="main",
            merge_sha="b" * 40,
        )
    )
    assert run.phase == RunPhase.MERGED
    late_pending_hold = runtime_store.enqueue_intent(
        kind=ControlIntentKind.HOLD,
        spec_id=spec.id,
        payload={"reason": "too late"},
        request_id="req-pending-late",
    )
    with pytest.raises(ValueError, match="already_merged"):
        engine.hold_spec(spec.id, reason="too late", request_id="req-pending-late")
    late_after = runtime_store.get_intent(late_pending_hold.id)
    assert late_after is not None and late_after.status == ControlIntentStatus.FAILED
    assert "already_merged" in (late_after.error or "")
