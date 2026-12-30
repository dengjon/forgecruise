"""Unit tests for FEAT-079: monotonic verify-profile escalation & two-command execution."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from forgecruise.config import (
    ProjectConfig,
    VerifyProfileRule,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.engine._helpers import (
    VerifyProfileError,
    resolve_verify_plan,
    run_verify_commands_supervised,
    run_worktree_verify,
    validate_verify_profile_escalation,
)
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CommandExecutionResult,
    ControlIntentStatus,
    SpecContract,
    SpecKind,
)
from forgecruise.runners.mock import MockRunner
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox, _VerifyExecutionResult


def _make_spec(
    *,
    spec_id: str = "FEAT-079",
    target_branch: str = "main",
    verify_cmd: str | None = None,
    fast_verify_cmd: str | None = None,
) -> SpecContract:
    return SpecContract(
        id=spec_id,
        kind=SpecKind.FEAT,
        slug="verify-escalation",
        title="Verify profile escalation",
        target_branch=target_branch,
        verify_cmd=verify_cmd,
        fast_verify_cmd=fast_verify_cmd,
    )


def test_two_command_escalation_preserves_errexit_and_trailing_comment(temp_repo: Path) -> None:
    """Two-command execution must run commands independently, never via `(<cmd1>) && (<cmd2>)`."""
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=[])
    wt, _base = sandbox.prepare_worktree("FEAT-079", "fc/FEAT-079-two-cmd", "main")
    try:
        # 1. Command 1 uses `set -e; false; echo continued`: shell-wrapping in `(...) && (...)`
        #    would silently disable POSIX `errexit` and exit 0! Independent execution MUST fail.
        cfg_errexit_1 = ProjectConfig(
            default_verify_cmd="true",
            verify_profiles=[
                VerifyProfileRule(
                    name="strict",
                    branches=["release/*"],
                    rank=50,
                    default_verify_cmd="echo profile_ran",
                )
            ],
        )
        spec_errexit_1 = _make_spec(verify_cmd="set -e; false; echo continued")
        res1 = run_worktree_verify(
            sandbox,
            cfg_errexit_1,
            spec_errexit_1,
            wt,
            stage="converge",
            forced_verify_profile="strict",
        )
        assert not res1.succeeded
        assert res1.exit_code != 0
        assert "continued" not in res1.stdout
        assert "profile_ran" not in res1.stdout

        # 2. Command 1 succeeds, Command 2 fails under `set -e`: Command 2 must preserve `errexit`.
        cfg_errexit_2 = ProjectConfig(
            default_verify_cmd="true",
            verify_profiles=[
                VerifyProfileRule(
                    name="strict",
                    branches=["release/*"],
                    rank=50,
                    default_verify_cmd="set -e; false; echo continued_profile",
                )
            ],
        )
        spec_ok_1 = _make_spec(verify_cmd="echo spec_ok")
        res2 = run_worktree_verify(
            sandbox,
            cfg_errexit_2,
            spec_ok_1,
            wt,
            stage="converge",
            forced_verify_profile="strict",
        )
        assert not res2.succeeded
        assert res2.exit_code != 0
        assert "spec_ok" in res2.stdout
        assert "continued_profile" not in res2.stdout

        # 3. Trailing `#` comments in BOTH commands must execute cleanly without syntax errors.
        cfg_comments = ProjectConfig(
            default_verify_cmd="true",
            verify_profiles=[
                VerifyProfileRule(
                    name="strict",
                    branches=["release/*"],
                    rank=50,
                    default_verify_cmd="echo profile_ok # trailing profile comment",
                )
            ],
        )
        spec_comments = _make_spec(verify_cmd="echo spec_ok # trailing spec comment")
        res3 = run_worktree_verify(
            sandbox,
            cfg_comments,
            spec_comments,
            wt,
            stage="converge",
            forced_verify_profile="strict",
        )
        assert res3.succeeded, res3.stderr
        assert "spec_ok" in res3.stdout
        assert "profile_ok" in res3.stdout
    finally:
        sandbox.cleanup_worktree(wt)


@pytest.mark.parametrize(
    ("first", "second"),
    [("sha256:a", "sha256:b"), ("sha256:a", None), (None, "sha256:b"), ("sha256:a", "sha256:a")],
)
def test_two_commands_require_consistent_runtime_identity(
    first: str | None, second: str | None
) -> None:
    def run_one(cmd: str, timeout: int | None) -> CommandExecutionResult:
        return _VerifyExecutionResult.create(
            command=cmd, exit_code=0, runtime_identity=first if cmd == "spec" else second
        )

    result = run_verify_commands_supervised(("spec", "profile"), run_one=run_one)
    assert isinstance(result, _VerifyExecutionResult)
    assert result.succeeded == (first == second)
    if first == second:
        assert result.runtime_identity == first
    else:
        assert "runtime identity" in result.stderr
        assert result.transient_exhausted


def test_two_command_shared_deadline_timeout_and_cancellation_between_commands() -> None:
    """Shared deadline shrinks across commands and stops/cancels before launching command 2."""
    # 1. Shared deadline expires during command 1 -> command 2 never runs, returns exit 124.
    executed: list[tuple[str, int | None]] = []

    def _slow_first(cmd: str, timeout_sec: int | None) -> CommandExecutionResult:
        executed.append((cmd, timeout_sec))
        time.sleep(1.05)
        return CommandExecutionResult(command=cmd, exit_code=0, stdout="ok1", duration_ms=1050)

    res_timeout = run_verify_commands_supervised(
        ("cmd1", "cmd2"),
        run_one=_slow_first,
        timeout_sec=1,
    )
    assert not res_timeout.succeeded
    assert res_timeout.exit_code == 124
    assert isinstance(res_timeout, _VerifyExecutionResult) and res_timeout.timed_out is True
    assert executed == [("cmd1", 1)]

    # 2. Partial elapsed time shrinks command 2's remaining integer timeout budget.
    seen_timeouts: list[tuple[str, int | None]] = []

    def _partial_first(cmd: str, timeout_sec: int | None) -> CommandExecutionResult:
        seen_timeouts.append((cmd, timeout_sec))
        if cmd == "cmd1":
            time.sleep(1.1)
        return CommandExecutionResult(command=cmd, exit_code=0, stdout=cmd, duration_ms=1100)

    res_shrunk = run_verify_commands_supervised(
        ("cmd1", "cmd2"),
        run_one=_partial_first,
        timeout_sec=5,
    )
    assert res_shrunk.succeeded
    assert seen_timeouts[0] == ("cmd1", 5)
    assert seen_timeouts[1][0] == "cmd2"
    assert seen_timeouts[1][1] is not None and seen_timeouts[1][1] < 5

    # 3. Cancellation between commands (stop_event set during command 1) skips command 2 cleanly.
    stop_ev = threading.Event()
    cancel_calls: list[str] = []

    def _cancel_after_first(cmd: str, _timeout_sec: int | None) -> CommandExecutionResult:
        cancel_calls.append(cmd)
        stop_ev.set()
        return CommandExecutionResult(command=cmd, exit_code=0, stdout="done1", duration_ms=5)

    res_cancel = run_verify_commands_supervised(
        ("cmd1", "cmd2"),
        run_one=_cancel_after_first,
        timeout_sec=30,
        stop_event=stop_ev,
    )
    assert not res_cancel.succeeded
    assert res_cancel.exit_code == 143
    assert isinstance(res_cancel, _VerifyExecutionResult) and res_cancel.cancelled is True
    assert cancel_calls == ["cmd1"]

    # 4. Shared timeout budget uses max(spec_timeout, profile_timeout).
    cfg = ProjectConfig(
        verify_timeout_sec=300,
        verify_profiles=[
            VerifyProfileRule(
                name="branch-long",
                branches=["release/*"],
                rank=10,
                default_verify_cmd="pytest -q",
                timeout_sec=900,
            ),
            VerifyProfileRule(
                name="strict-short",
                branches=["audit/*"],
                rank=50,
                default_verify_cmd="pytest --strict",
                timeout_sec=450,
            ),
            VerifyProfileRule(
                name="strict-longer",
                branches=["audit2/*"],
                rank=60,
                default_verify_cmd="pytest --strict2",
                timeout_sec=1200,
            ),
        ],
    )
    spec_rel = _make_spec(target_branch="release/v1", verify_cmd="pytest -k unit")
    plan_a = resolve_verify_plan(
        cfg, spec_rel, stage="converge", forced_verify_profile="strict-short"
    )
    assert plan_a.timeout_sec == 900
    assert plan_a.commands == ("pytest -k unit", "pytest --strict")

    plan_b = resolve_verify_plan(
        cfg, spec_rel, stage="converge", forced_verify_profile="strict-longer"
    )
    assert plan_b.timeout_sec == 1200
    assert plan_b.commands == ("pytest -k unit", "pytest --strict2")


def test_rank_monotonicity_equal_rank_downgrade_missing_and_branch_precedence() -> None:
    """Validate strict upward rank progression, idempotency, fail-closed checks, and precedence."""
    cfg = ProjectConfig(
        default_verify_cmd="pytest -q",
        verify_profiles=[
            VerifyProfileRule(
                name="base-zero",
                branches=["dev/*"],
                rank=0,
                default_verify_cmd="pytest -q -m dev",
            ),
            VerifyProfileRule(
                name="peer-zero",
                branches=["other/*"],
                rank=0,
                default_verify_cmd="pytest -q -m peer",
            ),
            VerifyProfileRule(
                name="staging",
                branches=["staging/*"],
                rank=20,
                converge_verify_cmd="pytest -q -m staging",
            ),
            VerifyProfileRule(
                name="staging-peer",
                branches=["staging2/*"],
                rank=20,
                default_verify_cmd="pytest -q -m staging2",
            ),
            VerifyProfileRule(
                name="release",
                branches=["release/*"],
                rank=50,
                default_verify_cmd="pytest -q -m release",
            ),
            VerifyProfileRule(
                name="no-cmd",
                branches=["noop/*"],
                rank=80,
                timeout_sec=600,
            ),
        ],
    )
    spec_unprofiled = _make_spec(target_branch="main", verify_cmd="pytest -k smoke")

    # Unprofiled baseline has rank -1 -> rank-0 profile is strict upward escalation!
    assert validate_verify_profile_escalation(cfg, spec_unprofiled, "base-zero") == (
        None,
        -1,
        0,
        True,
    )
    # Same-name escalation -> idempotent no-op.
    assert validate_verify_profile_escalation(
        cfg, spec_unprofiled, "base-zero", current_forced_profile="base-zero"
    ) == ("base-zero", 0, 0, False)
    # Equal-rank different-name -> rejected fail-closed.
    with pytest.raises(VerifyProfileError, match="equal-rank"):
        validate_verify_profile_escalation(
            cfg, spec_unprofiled, "peer-zero", current_forced_profile="base-zero"
        )
    # Strict upward escalation 0 -> 20 -> 50 succeeds.
    assert validate_verify_profile_escalation(
        cfg, spec_unprofiled, "staging", current_forced_profile="base-zero"
    ) == ("base-zero", 0, 20, True)
    assert validate_verify_profile_escalation(
        cfg, spec_unprofiled, "release", current_forced_profile="staging"
    ) == ("staging", 20, 50, True)
    # Equal-rank different-name at rank 20 -> rejected.
    with pytest.raises(VerifyProfileError, match="equal-rank"):
        validate_verify_profile_escalation(
            cfg, spec_unprofiled, "staging-peer", current_forced_profile="staging"
        )
    # Downgrade 50 -> 20 -> rejected.
    with pytest.raises(VerifyProfileError, match="downgrade"):
        validate_verify_profile_escalation(
            cfg, spec_unprofiled, "staging", current_forced_profile="release"
        )
    # Missing profile or commandless profile -> rejected fail-closed.
    with pytest.raises(VerifyProfileError, match="Unknown verify profile"):
        validate_verify_profile_escalation(cfg, spec_unprofiled, "does-not-exist")
    with pytest.raises(VerifyProfileError, match="neither converge_verify_cmd nor"):
        validate_verify_profile_escalation(cfg, spec_unprofiled, "no-cmd")

    # Active forced_verify_profile deleted or stripped of command -> fails closed everywhere!
    with pytest.raises(VerifyProfileError, match="no longer exists"):
        validate_verify_profile_escalation(
            cfg, spec_unprofiled, "release", current_forced_profile="deleted-profile"
        )
    with pytest.raises(VerifyProfileError, match="no longer exists"):
        resolve_verify_plan(
            cfg, spec_unprofiled, stage="converge", forced_verify_profile="deleted-profile"
        )
    with pytest.raises(VerifyProfileError, match="neither converge_verify_cmd nor"):
        resolve_verify_plan(cfg, spec_unprofiled, stage="converge", forced_verify_profile="no-cmd")

    # Stronger branch rule precedence: branch rule (rank=50) > forced profile (rank=20).
    spec_release = _make_spec(target_branch="release/v2", verify_cmd="pytest -k smoke")
    # Escalating to same-name branch rule -> idempotent no-op.
    assert validate_verify_profile_escalation(cfg, spec_release, "release") == (
        "release",
        50,
        50,
        False,
    )
    # Attempting to set weaker profile than branch rule -> rejected even if forced was weaker.
    with pytest.raises(VerifyProfileError, match="downgrade"):
        validate_verify_profile_escalation(
            cfg, spec_release, "staging", current_forced_profile="base-zero"
        )
    # Runtime resolution honors stronger branch rule while preserving 2-command execution!
    plan = resolve_verify_plan(cfg, spec_release, stage="converge", forced_verify_profile="staging")
    assert plan.profile_name == "release"
    assert plan.commands == ("pytest -k smoke", "pytest -q -m release")

    # Identical spec.verify_cmd and escalated profile command collapses to 1-element tuple.
    spec_same_cmd = _make_spec(target_branch="main", verify_cmd="pytest -q -m release")
    plan_same = resolve_verify_plan(
        cfg, spec_same_cmd, stage="converge", forced_verify_profile="release"
    )
    assert plan_same.commands == ("pytest -q -m release",)


def test_store_apply_spec_verify_profile_transactional_and_preserves_hold(
    runtime_store: RuntimeStore,
) -> None:
    """`apply_spec_verify_profile` preserves hold columns, emits event, and replays request_id."""
    runtime_store.apply_spec_hold(spec_id="FEAT-079", held=True, reason="freeze", actor="ops")

    controls, intent, event, changed = runtime_store.apply_spec_verify_profile(
        spec_id="FEAT-079",
        profile_name="strict",
        validator=lambda cur: (cur, -1, 50, True),
        actor="sec-lead",
        request_id="req-esc-1",
    )
    assert changed is True
    assert controls.forced_verify_profile == "strict"
    # Orthogonal hold columns are preserved intact!
    assert controls.held is True
    assert controls.hold_reason == "freeze"
    assert controls.held_by == "ops"
    assert intent is not None and intent.status == ControlIntentStatus.APPLIED
    assert event is not None and event.event_type == "run.verify_profile_escalated"
    assert event.payload["profile"] == "strict"
    assert event.payload["previous_rank"] == -1
    assert event.payload["rank"] == 50
    assert event.payload["actor"] == "sec-lead"
    assert event.payload["request_id"] == "req-esc-1"

    # Replaying the same request_id returns existing intent with zero extra events.
    def _must_not_run(_cur: str | None) -> tuple[str | None, int, int, bool]:
        raise AssertionError("should replay before validate")

    controls_dup, intent_dup, event_dup, changed_dup = runtime_store.apply_spec_verify_profile(
        spec_id="FEAT-079",
        profile_name="strict",
        validator=_must_not_run,
        actor="sec-lead",
        request_id="req-esc-1",
    )
    assert changed_dup is False
    assert event_dup is None
    assert intent_dup is not None and intent_dup.id == intent.id
    assert controls_dup.forced_verify_profile == "strict"
    assert len(runtime_store.list_events_by_types(["run.verify_profile_escalated"])) == 1


def test_fingerprint_invalidation_for_forced_profile_and_ordered_command_tuple(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """`resolve_verify_profile` & `verification_fingerprint` hash forced profile + command order."""
    cfg = ProjectConfig(
        default_verify_cmd="pytest -q",
        verify_profiles=[
            VerifyProfileRule(
                name="strict-a",
                branches=["release/*"],
                rank=20,
                default_verify_cmd="echo cmdB",
            ),
            VerifyProfileRule(
                name="strict-b",
                branches=["audit/*"],
                rank=30,
                default_verify_cmd="echo cmdA",
            ),
        ],
    )
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec_store.ensure_dirs()
    eng = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=GitWorktreeSandbox(temp_repo, protected_paths=[]),
        runner=MockRunner(),
        host=LocalGitAdapter(temp_repo, runtime_store),
    )
    spec_ab = _make_spec(spec_id="FEAT-079", verify_cmd="echo cmdA")
    spec_ba = _make_spec(spec_id="FEAT-080", verify_cmd="echo cmdB")

    fp_base = eng.runtime.verification_fingerprint(spec_ab, "a" * 40, stage="converge")
    vp_ab = eng.runtime.resolve_verify_profile(
        spec_ab, stage="converge", forced_verify_profile="strict-a"
    )
    vp_ba = eng.runtime.resolve_verify_profile(
        spec_ba, stage="converge", forced_verify_profile="strict-b"
    )
    assert vp_ab != vp_ba

    # Persisting forced_verify_profile immediately invalidates prior fingerprint!
    runtime_store.apply_spec_verify_profile(
        spec_id=spec_ab.id,
        profile_name="strict-a",
        validator=lambda cur: (cur, -1, 20, True),
    )
    fp_escalated = eng.runtime.verification_fingerprint(spec_ab, "a" * 40, stage="converge")
    assert fp_escalated != fp_base


def test_verify_merge_trial_uses_fresh_isolated_checkout_per_command(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """`verify_merge_trial` gives each command its own clean checkout (no cmd1 artifact leak)."""
    from forgecruise.engine._runtime import MergeTrial

    cfg = ProjectConfig(default_verify_cmd="true")
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec_store.ensure_dirs()
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=[])
    eng = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=MockRunner(),
        host=LocalGitAdapter(temp_repo, runtime_store),
    )
    head_sha = eng.runtime.resolve_target_branch_sha("main")
    trial = MergeTrial(
        target_sha=head_sha,
        head_sha=head_sha,
        checkout_sha=head_sha,
        envelope_digest="digest",
    )
    cmd1 = 'python3 -c \'open("junit.xml", "w").write("<ok/>")\''
    cmd2 = (
        "python3 -c 'import pathlib, sys; "
        'sys.exit(0 if not pathlib.Path("junit.xml").exists() else 9)\''
    )
    res = eng.runtime.verify_merge_trial(trial, (cmd1, cmd2), stop_event=None, timeout_sec=60)
    assert res.succeeded, f"stdout={res.stdout!r} stderr={res.stderr!r}"


def test_direct_set_verify_profile_preserves_pending_higher_rank_intents(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Direct same-name no-op or lower-rank escalation never kills higher-rank pending intents."""
    from forgecruise.models import ControlIntentKind

    cfg = ProjectConfig(
        default_verify_cmd="true",
        verify_profiles=[
            VerifyProfileRule(name="fast", branches=["main"], rank=10, default_verify_cmd="true"),
            VerifyProfileRule(
                name="medium", branches=["dev/*"], rank=30, default_verify_cmd="true"
            ),
            VerifyProfileRule(
                name="strict", branches=["release/*"], rank=50, default_verify_cmd="true"
            ),
            VerifyProfileRule(
                name="audit", branches=["audit/*"], rank=80, default_verify_cmd="true"
            ),
        ],
    )
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec_store.ensure_dirs()
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="preserve-higher-intent",
        title="Preserve higher pending intent",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    eng = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=GitWorktreeSandbox(temp_repo, protected_paths=[]),
        runner=MockRunner(),
        host=LocalGitAdapter(temp_repo, runtime_store),
    )

    # Queue high-rank `strict` (rank 50) as PENDING.
    pending_strict = runtime_store.enqueue_intent(
        kind=ControlIntentKind.SET_VERIFY_PROFILE,
        spec_id=spec.id,
        payload={"profile": "strict"},
        actor="sec-lead",
    )

    stale = [
        runtime_store.enqueue_intent(
            kind=ControlIntentKind.SET_VERIFY_PROFILE, spec_id=spec.id, payload={"profile": name}
        )
        for name in ("fast", "removed", "audit\n")
    ]
    # 1. Direct same-name no-op (`fast`, rank 10) must keep `strict` PENDING.
    eng.set_verify_profile(spec.id, profile="fast")
    for intent in stale:
        settled = runtime_store.get_intent(intent.id)
        assert settled is not None and settled.status == ControlIntentStatus.FAILED
    assert runtime_store.get_spec_controls(spec.id).forced_verify_profile is None
    assert runtime_store.get_intent(pending_strict.id).status == ControlIntentStatus.PENDING  # type: ignore[union-attr]

    # 2. Direct lower-rank escalation (`medium`, rank 30 < 50) must STILL keep `strict` PENDING.
    eng.set_verify_profile(spec.id, profile="medium")
    assert runtime_store.get_spec_controls(spec.id).forced_verify_profile == "medium"
    assert runtime_store.get_intent(pending_strict.id).status == ControlIntentStatus.PENDING  # type: ignore[union-attr]

    # 3. Direct higher-rank escalation (`audit`, rank 80 > 50) supersedes lower-rank `strict`.
    eng.set_verify_profile(spec.id, profile="audit")
    assert runtime_store.get_spec_controls(spec.id).forced_verify_profile == "audit"
    assert runtime_store.get_intent(pending_strict.id).status == ControlIntentStatus.FAILED  # type: ignore[union-attr]


def test_autofix_receives_active_escalated_verify_cmd_plan(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """When escalated verify triggers Auto-Fix, CodingRequest.verify_cmd gets escalated plan."""
    from forgecruise.models import CodingRequest, CodingResult, RunPhase

    cfg = ProjectConfig(
        default_branch="main",
        protected_branches=[],
        default_verify_cmd="true",
        max_autofix_rounds=1,
        verify_profiles=[
            VerifyProfileRule(
                name="strict",
                branches=["release/*"],
                rank=50,
                default_verify_cmd="test -f app/strict_ok.txt",
            )
        ],
    )
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec_store.ensure_dirs()
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="autofix-escalated-cmd",
        title="Auto-Fix receives escalated verify cmd",
        target_branch="main",
        allowed_paths=["app/"],
        verify_cmd="echo spec_check_ok",
    )
    spec_store.mark_ready(spec.id)

    seen_autofix_cmds: list[str | None] = []

    class _RecordingRunner(MockRunner):
        def run_coding(self, request: CodingRequest, active_lessons: list) -> CodingResult:  # type: ignore[type-arg]
            if request.is_autofix:
                seen_autofix_cmds.append(request.verify_cmd)
                (request.worktree_path / "app" / "strict_ok.txt").write_text(
                    "ok\n", encoding="utf-8"
                )
                return CodingResult(summary="created strict marker", duration_ms=5)
            return super().run_coding(request, active_lessons)

    eng = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths),
        runner=_RecordingRunner(),
        host=LocalGitAdapter(temp_repo, runtime_store),
    )
    eng.set_verify_profile(spec.id, profile="strict")
    run = eng.execute_spec(spec)
    assert run.phase == RunPhase.MERGED, run.status_reason
    assert len(seen_autofix_cmds) == 1
    assert seen_autofix_cmds[0] is not None
    assert "echo spec_check_ok" in seen_autofix_cmds[0]
    assert "test -f app/strict_ok.txt" in seen_autofix_cmds[0]


def test_verify_idle_timeout_changes_profile_fingerprint_and_policy_digest(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Changing verify_idle_timeout_sec invalidates both fingerprint and policy digest."""
    from forgecruise.engine._stages import _compute_verify_policy_digest

    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec_store.ensure_dirs()
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="idle-timeout-digest",
        title="Verify idle timeout affects fingerprint and digest",
        target_branch="main",
        allowed_paths=["app/"],
        verify_cmd="true",
    )

    def _make_engine(idle_sec: int) -> WorkflowEngine:
        cfg = ProjectConfig(
            default_branch="main",
            protected_branches=[],
            default_verify_cmd="true",
            verify_idle_timeout_sec=idle_sec,
        )
        return WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=runtime_store,
            sandbox=GitWorktreeSandbox(
                temp_repo,
                protected_paths=cfg.protected_paths,
                verify_idle_timeout_sec=idle_sec,
            ),
            runner=MockRunner(),
            host=LocalGitAdapter(temp_repo, runtime_store),
        )

    eng_off = _make_engine(0)
    eng_30 = _make_engine(30)
    assert eng_off.runtime.resolve_verify_profile(
        spec, stage="converge"
    ) != eng_30.runtime.resolve_verify_profile(spec, stage="converge")
    assert _compute_verify_policy_digest(eng_off.runtime) != _compute_verify_policy_digest(
        eng_30.runtime
    )


def test_two_command_escalation_preserves_timeout_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two-command verification forwards idle timeout_reason and marks deadline exhaustion."""
    from forgecruise.engine._helpers import run_verify_commands_supervised
    from forgecruise.workspace import _VerifyExecutionResult

    res_idle = run_verify_commands_supervised(
        ("cmd1", "cmd2"),
        run_one=lambda cmd, _t: (
            _VerifyExecutionResult.create(command=cmd, exit_code=0, duration_ms=5)
            if cmd == "cmd1"
            else _VerifyExecutionResult.create(
                command=cmd,
                exit_code=124,
                stderr="idle hang",
                duration_ms=20,
                timed_out=True,
                timeout_reason="idle",
            )
        ),
        timeout_sec=60,
    )
    assert isinstance(res_idle, _VerifyExecutionResult)
    assert res_idle.timed_out is True
    assert res_idle.timeout_reason == "idle"

    clock = {"now": 100.0}
    monkeypatch.setattr("forgecruise.engine._helpers.time.monotonic", lambda: clock["now"])

    def _run_slow_first(cmd: str, _t: int | None) -> _VerifyExecutionResult:
        clock["now"] += 70.0
        return _VerifyExecutionResult.create(command=cmd, exit_code=0, duration_ms=70_000)

    res_deadline = run_verify_commands_supervised(
        ("cmd1", "cmd2"),
        run_one=_run_slow_first,
        timeout_sec=60,
    )
    assert isinstance(res_deadline, _VerifyExecutionResult)
    assert res_deadline.timed_out is True
    assert res_deadline.timeout_reason == "ceiling"
