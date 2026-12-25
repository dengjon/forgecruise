"""Regression tests for PROMOTE-006 round-2 security & correctness hardening."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
from forgecruise.cli.main import app as cli_app
from forgecruise.config import (
    BoundaryPolicyConfig,
    HandoffMode,
    ProjectConfig,
    ReviewPolicyConfig,
    WorkerRole,
    compute_boundary_policy_digest,
    save_config,
)
from forgecruise.council import CouncilExecutionPlan, CouncilTriggerReason, ResolvedCouncilMember
from forgecruise.engine import WorkflowEngine
from forgecruise.engine.planner import RESUME_AFTER_BOUNDARY_APPROVAL, WorkPlanner
from forgecruise.handoff import GitStateChannel
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    AllowedPathsMode,
    ApprovedPathBlob,
    BoundaryApprovalGrant,
    BoundaryNonWaivableReason,
    CodeAnchor,
    CodingRequest,
    CodingResult,
    ControlIntentKind,
    FindingSeverity,
    FindingVerificationVerdict,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    Lesson,
    NeedsHumanGate,
    PathBoundaryCheck,
    ReasoningEffort,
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
    compute_spec_sha,
)
from forgecruise.models import TestIntegrityMode as IntegrityMode
from forgecruise.ports import AgentRunner
from forgecruise.projections import project_spec_views
from forgecruise.review import ReviewOrchestrator
from forgecruise.runners._protocol import build_review_prompt
from forgecruise.runners.mock import MockRunner
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox, WorkspaceError
from typer.testing import CliRunner


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "user.email", "tester@example.com")
    (repo / ".gitignore").write_text("node_modules/\n.pytest_cache/\n", encoding="utf-8")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    (repo / "app").mkdir(exist_ok=True)
    (repo / "app" / "service.py").write_text(
        'def greet(name: str) -> str:\n    return f"Hello, {name}!"\n',
        encoding="utf-8",
    )
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_service.py").write_text(
        "from app.service import greet\n\n"
        "def test_greet() -> None:\n"
        '    assert greet("A") == "Hello, A!"\n',
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: initial commit")
    return _git(repo, "rev-parse", "HEAD")


def _build_engine(repo: Path, state_dir: Path) -> tuple[WorkflowEngine, FilesystemSpecStore]:
    cfg = ProjectConfig(
        project_name="demo",
        default_branch="main",
        protected_paths=["secrets/**"],
        boundary_policy=BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.HARD,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
    )
    spec_store = FilesystemSpecStore(repo / "specs")
    store = RuntimeStore(state_dir / "runtime.db")
    sandbox = GitWorktreeSandbox(
        repo_root=repo,
        worktrees_root=state_dir / "worktrees",
        state_dir=state_dir,
        protected_paths=cfg.protected_paths,
        boundary_policy=cfg.boundary_policy,
    )
    host = LocalGitAdapter(repo, store)
    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=MockRunner(),
        host=host,
    )
    return engine, spec_store


def test_run_verify_detached_checkout_blocks_escaping_committed_symlink(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    sandbox = GitWorktreeSandbox(
        repo_root=repo,
        worktrees_root=tmp_path / "state" / "worktrees",
        state_dir=tmp_path / "state",
        protected_paths=[],
    )
    wt, _base = sandbox.prepare_worktree("FIX-101", "fc/FIX-101-symlink", "main")

    # Internal relative symlink is allowed and verifies cleanly.
    (wt / "docs").mkdir()
    (wt / "docs" / "readme_link.md").symlink_to("../README.md")
    sandbox.commit_all(wt, "docs: add internal relative symlink")
    ok_res = sandbox.run_verify(wt, "python3 -c 'print(1)'")
    assert ok_res.exit_code == 0

    # Committed symlink escaping checkout into worktree's ignored Coding inputs must fail closed.
    poison_dir = wt / "node_modules"
    poison_dir.mkdir()
    (poison_dir / "poison.txt").write_text("pwned\n", encoding="utf-8")
    (wt / "app" / "escape_link").symlink_to(poison_dir / "poison.txt")
    sandbox.commit_all(wt, "test: commit escaping symlink")

    marker = tmp_path / "verify_ran.txt"
    with pytest.raises(WorkspaceError, match="escapes verification checkout"):
        sandbox.run_verify(wt, f'python3 -c \'open({str(marker)!r}, "w").write("ran")\'')
    assert not marker.exists()

    # Dirty worktree with ignored inputs must not silently verify stale HEAD.
    (wt / "app" / "escape_link").unlink()
    sandbox.commit_all(wt, "fix: remove escaping symlink")
    (wt / "app" / "service.py").write_text("BROKEN SYNTAX (\n", encoding="utf-8")
    dirty_res = sandbox.run_verify(wt, "python3 -c 'print(1)'")
    assert dirty_res.exit_code == 1
    assert "dirty worktree containing ignored inputs" in dirty_res.stderr


def test_check_paths_redacts_token_bearing_filenames_in_text_and_json(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    cfg = ProjectConfig(
        project_name="demo",
        default_branch="main",
        protected_paths=["secrets/**"],
        boundary_policy=BoundaryPolicyConfig(allowed_paths_mode=AllowedPathsMode.HARD),
    )
    save_config(repo, cfg)
    spec_store = FilesystemSpecStore(repo / "specs")
    spec = spec_store.create_spec(
        spec_id="FIX-102",
        slug="redact-check-paths",
        title="Redact check paths",
        kind=SpecKind.FIX,
        target_branch="main",
        allowed_paths=["app/"],
        body_markdown="## Goal\nCheck redaction.\n",
    )
    sandbox = GitWorktreeSandbox(
        repo_root=repo,
        worktrees_root=tmp_path / "worktrees",
        protected_paths=cfg.protected_paths,
        boundary_policy=cfg.boundary_policy,
    )
    wt, _ = sandbox.prepare_worktree(spec.id, "fc/FIX-102-redact", "main")
    secret_token = "ghp_" + "1234567890abcdef" * 2 + "1234"
    (wt / "secrets").mkdir()
    (wt / "secrets" / f"{secret_token}.txt").write_text("x\n", encoding="utf-8")

    runner = CliRunner()
    res_text = runner.invoke(
        cli_app,
        [
            "check",
            "paths",
            spec.id,
            "--worktree",
            str(wt),
            "--base-sha",
            base_sha,
            "--path",
            str(repo),
        ],
    )
    assert res_text.exit_code == 1
    assert secret_token not in res_text.output

    res_json = runner.invoke(
        cli_app,
        [
            "check",
            "paths",
            spec.id,
            "--worktree",
            str(wt),
            "--base-sha",
            base_sha,
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert res_json.exit_code == 1
    assert secret_token not in res_json.output
    parsed = json.loads(res_json.stdout)
    assert parsed["ok"] is False
    assert all(secret_token not in p for p in parsed["unauthorized_protected"])


def test_handoff_worktree_rejects_unowned_or_mismatched_boundary_grant(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    engine, spec_store = _build_engine(repo, tmp_path / "state")
    try:
        spec = spec_store.create_spec(
            spec_id="FIX-103",
            slug="handoff-grant-ownership",
            title="Handoff grant ownership",
            kind=SpecKind.FIX,
            target_branch="main",
            allowed_paths=["app/"],
            body_markdown="## Goal\nValidate grant.\n",
        )
        wt, _ = engine.sandbox.prepare_worktree(spec.id, "fc/FIX-103-grant", "main")
        (wt / "secrets").mkdir()
        (wt / "secrets" / "cfg.txt").write_text("v1\n", encoding="utf-8")
        head_sha = engine.sandbox.commit_all(wt, "feat: touch protected path")

        forged_grant = BoundaryApprovalGrant(
            run_id="run-nonexistent",
            base_sha=base_sha,
            head_sha=head_sha,
            spec_sha=compute_spec_sha(spec),
            policy_digest=compute_boundary_policy_digest(
                engine.config.protected_paths, engine.config.boundary_policy
            ),
            approved_entries=[
                ApprovedPathBlob(
                    path="secrets/cfg.txt",
                    base_blob_oid=None,
                    base_mode=None,
                    head_blob_oid=_git(wt, "rev-parse", f"{head_sha}:secrets/cfg.txt"),
                    head_mode="100644",
                )
            ],
        )
        with pytest.raises(ValueError, match="does not match active stored run"):
            engine.handoff_worktree(spec, wt, base_sha=base_sha, grant=forged_grant)

        valid_grant = forged_grant.model_copy(update={"run_id": "run-owned"})
        engine.store.create_run(
            RunRecord(
                id=valid_grant.run_id,
                spec_id=spec.id,
                phase=RunPhase.IN_REVIEW,
                branch_name="fc/FIX-103-grant",
                target_branch="main",
                base_sha=base_sha,
                head_sha=head_sha,
                boundary_approval=valid_grant,
            )
        )
        changed = spec_store.mark_ready(spec.id)
        assert compute_spec_sha(changed) != valid_grant.spec_sha
        with pytest.raises(ValueError, match="Stale"):
            engine.handoff_worktree(
                changed, wt, base_sha=base_sha, grant=valid_grant, spec_sha=valid_grant.spec_sha
            )

        # Grant belonging to a different Spec is also rejected.
        other_run = RunRecord(
            id="run-other",
            spec_id="FIX-999",
            phase=RunPhase.NEEDS_HUMAN,
            branch_name="fc/FIX-999",
            target_branch="main",
            base_sha=base_sha,
            head_sha=head_sha,
            boundary_approval=forged_grant.model_copy(update={"run_id": "run-other"}),
        )
        engine.store.create_run(other_run)
        with pytest.raises(ValueError, match="does not match active stored run"):
            engine.handoff_worktree(
                spec,
                wt,
                base_sha=base_sha,
                grant=other_run.boundary_approval,
            )
    finally:
        engine.store.close()


def test_validate_retained_worktree_supports_symlinked_ancestor_and_orca_worktree(
    tmp_path: Path,
) -> None:
    real_base = tmp_path / "real_base"
    real_base.mkdir()
    link_base = tmp_path / "link_base"
    link_base.symlink_to(real_base)

    repo = link_base / "repo"
    base_sha = _init_repo(repo)
    engine, _spec_store = _build_engine(repo, link_base / "state")
    try:
        wt, _ = engine.sandbox.prepare_worktree("FIX-104", "fc/FIX-104-sym", "main")
        run = RunRecord(
            id="run-sym",
            spec_id="FIX-104",
            phase=RunPhase.NEEDS_HUMAN,
            branch_name="fc/FIX-104-sym",
            target_branch="main",
            worktree_path=str(wt),
            base_sha=base_sha,
            head_sha=base_sha,
        )
        assert engine.runtime.validate_retained_worktree(run) == wt

        # Orca-managed worktree lives outside sandbox.worktrees_root but is registered to repo.
        orca_wt = tmp_path / "orca_worktrees" / "FIX-104"
        orca_wt.parent.mkdir(parents=True, exist_ok=True)
        _git(repo, "worktree", "add", "-b", "fc/FIX-104-orca", str(orca_wt), "main")
        orca_run = RunRecord(
            id="run-orca",
            spec_id="FIX-104",
            phase=RunPhase.NEEDS_HUMAN,
            branch_name="fc/FIX-104-orca",
            target_branch="main",
            worktree_path=str(orca_wt),
            base_sha=base_sha,
            head_sha=base_sha,
            ade_provider="orca",
            ade_workspace_ref="wt-orca-123",
        )
        assert engine.runtime.validate_retained_worktree(orca_run) == orca_wt

        # Non-Orca run pointing outside sandbox.worktrees_root must still fail closed.
        non_orca = orca_run.model_copy(update={"ade_provider": None, "ade_workspace_ref": None})
        with pytest.raises(ValueError, match="Invalid managed worktree"):
            engine.runtime.validate_retained_worktree(non_orca)
    finally:
        engine.store.close()


def test_regate_promotion_handles_missing_worktree_and_gates_no_grant_drift(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    engine, spec_store = _build_engine(repo, tmp_path / "state")
    try:
        # Prepare integration branch touching a protected path.
        _git(repo, "checkout", "-b", "feat/promo-src")
        # Only the link is changed. Its protected target requires live member authorization.
        (repo / "app" / "link").symlink_to("../secrets/policy.txt")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "feat: member change (FEAT-201)")
        source_sha = _git(repo, "rev-parse", "HEAD")
        _git(repo, "checkout", "main")

        member = spec_store.create_spec(
            spec_id="FEAT-201",
            slug="member-spec",
            title="Member spec",
            kind=SpecKind.FEAT,
            target_branch="feat/promo-src",
            allowed_paths=["app/"],
            authorized_protected_paths=["secrets/policy.txt"],
            body_markdown="## Goal\nMember.\n",
        )
        spec_store.set_status(member.id, SpecStatus.MERGED)
        promo = spec_store.create_spec(
            spec_id="PROMOTE-201",
            slug="promote-feat-promo-src",
            title="Promote feat/promo-src",
            kind=SpecKind.FEAT,
            target_branch="main",
            promote_from="feat/promo-src",
            allowed_paths=["app/"],
            body_markdown="## Goal\nPromote.\n",
        )

        # Case 1: Grant exists, target drifted, AND retained worktree was deleted -> must NOT crash,
        # must invalidate grant and pause cleanly at Gate #2.
        stale_grant = BoundaryApprovalGrant(
            run_id="run-promo-stale",
            base_sha=base_sha,
            head_sha=source_sha,
            spec_sha="0" * 64,
            policy_digest=engine.runtime.boundary_policy_digest(),
            approved_entries=[],
        )
        run_with_grant = engine.store.create_run(
            RunRecord(
                id="run-promo-stale",
                spec_id=promo.id,
                phase=RunPhase.NEEDS_HUMAN,
                needs_human_gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
                branch_name="feat/promo-src",
                target_branch="main",
                worktree_path=str(tmp_path / "missing-worktree"),
                base_sha=base_sha,
                head_sha=source_sha,
                pr_approved=True,
                pause_revision=1,
                boundary_approval=stale_grant,
            )
        )
        paused = engine.runtime.regate_promotion(promo, run_with_grant, base_sha)
        assert paused is not None
        assert paused.phase == RunPhase.NEEDS_HUMAN
        assert paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused.boundary_approval is None
        assert paused.pr_approved is False
        assert paused.pause_revision == 2

        # Case 2: No grant (boundary_approval=None), initially authorized by member FEAT-201.
        run_no_grant = engine.store.create_run(
            RunRecord(
                id="run-promo-nogrant",
                spec_id=promo.id,
                phase=RunPhase.NEEDS_HUMAN,
                needs_human_gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
                branch_name="feat/promo-src",
                target_branch="main",
                worktree_path=None,
                base_sha=base_sha,
                head_sha=source_sha,
                changed_files=["app/link"],
                pr_approved=True,
                pause_revision=0,
                boundary_approval=None,
            )
        )
        # While member FEAT-201 authorizes secrets/policy.txt, regate_promotion allows proceed.
        assert engine.runtime.regate_promotion(promo, run_no_grant, base_sha) is None

        # When member FEAT-201 is closed (or envelope shrinks), regate_promotion MUST block!
        spec_store.set_status(member.id, SpecStatus.CLOSED)
        paused2 = engine.runtime.regate_promotion(promo, run_no_grant, base_sha)
        assert paused2 is not None
        assert paused2.phase == RunPhase.NEEDS_HUMAN
        assert paused2.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused2.pr_approved is False
        assert paused2.pause_revision == 1
    finally:
        engine.store.close()


def test_planner_blocks_boundary_approved_promotion_when_branch_not_drained(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    engine, spec_store = _build_engine(repo, tmp_path / "state")
    try:
        member = spec_store.create_spec(
            spec_id="FEAT-301",
            slug="active-member",
            title="Active member",
            kind=SpecKind.FEAT,
            target_branch="feat/drain-branch",
            allowed_paths=["app/"],
            body_markdown="## Goal\nMember.\n",
        )
        spec_store.set_status(member.id, SpecStatus.READY)
        promo = spec_store.create_spec(
            spec_id="PROMOTE-301",
            slug="promote-drain-branch",
            title="Promote drain branch",
            kind=SpecKind.FEAT,
            target_branch="main",
            promote_from="feat/drain-branch",
            allowed_paths=["app/"],
            spec_review=False,
            body_markdown="## Goal\nPromote.\n",
        )
        spec_store.set_status(promo.id, SpecStatus.READY)
        run = engine.store.create_run(
            RunRecord(
                id="run-promo-drain",
                spec_id=promo.id,
                phase=RunPhase.NEEDS_HUMAN,
                stage=RunStage.CONVERGE,
                needs_human_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                branch_name="feat/drain-branch",
                target_branch="main",
                base_sha=base_sha,
                head_sha=base_sha,
                pause_revision=1,
                boundary_check=PathBoundaryCheck(
                    passed=False,
                    outside_allowed=["other.py"],
                    waivable=True,
                ),
            )
        )
        engine.store.enqueue_intent(
            spec_id=promo.id,
            kind=ControlIntentKind.APPROVE_BOUNDARY,
            payload={"run_id": run.id, "head_sha": base_sha, "pause_revision": 1},
        )

        drained_flag = {"value": False}
        planner = WorkPlanner(
            engine.runtime,
            is_promotion_drained=lambda _spec, _specs: drained_flag["value"],
        )
        specs = spec_store.list_specs()
        plans_blocked = planner.collect_plans(
            specs=specs,
            envelopes_by_id={},
            effective_role=WorkerRole.ALL,
            effective_owner=None,
            normalized_spec_id=promo.id,
        )
        assert plans_blocked == []

        drained_flag["value"] = True
        plans_ready = planner.collect_plans(
            specs=specs,
            envelopes_by_id={},
            effective_role=WorkerRole.ALL,
            effective_owner=None,
            normalized_spec_id=promo.id,
        )
        assert len(plans_ready) == 1
        assert plans_ready[0].action == RESUME_AFTER_BOUNDARY_APPROVAL
    finally:
        engine.store.close()


def test_project_spec_views_redacts_token_like_remote_executor_host() -> None:
    token_host = "ghp_" + "1234567890abcdef" * 2 + "1234"
    head_sha = "a" * 40
    spec = SpecContract(
        id="FIX-105",
        title="Remote host redaction",
        kind=SpecKind.FIX,
        status=SpecStatus.NEEDS_HUMAN,
        target_branch="main",
    )
    env = HandoffEnvelope(
        project_id="demo",
        spec_id="FIX-105",
        spec_sha=compute_spec_sha(spec),
        executor_host=token_host,
        stage=HandoffStage.CONVERGE,
        state=HandoffState.NEEDS_HUMAN,
        gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
        reason="Boundary paused",
        head_sha=head_sha,
    )
    views = project_spec_views(
        [spec],
        latest_runs_by_spec={},
        run_counts_by_spec={},
        spec_updated_by_id={},
        handoff_envelopes={"FIX-105": env},
        handoff_mode="git_state",
        local_host_id="local-box",
    )
    assert len(views) == 1
    assert token_host not in (views[0].suggested_cli or "")
    assert views[0].boundary_pause is not None
    assert token_host not in (views[0].boundary_pause.executor_host or "")


@pytest.mark.parametrize("delete", [False, True])
@pytest.mark.parametrize("council", [False, True])
def test_full_scope_autofix_review_merges_incremental_test_weakening_evidence(
    tmp_path: Path,
    delete: bool,
    council: bool,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    sandbox = GitWorktreeSandbox(
        repo_root=repo,
        worktrees_root=tmp_path / "worktrees",
        protected_paths=[],
        boundary_policy=BoundaryPolicyConfig(test_integrity_mode=IntegrityMode.AUDIT),
    )
    spec = SpecContract(
        id="FIX-106",
        title="Full scope incremental test audit",
        kind=SpecKind.FIX,
        status=SpecStatus.READY,
        target_branch="main",
        allowed_paths=["app/", "tests/"],
    )
    wt, base_sha = sandbox.prepare_worktree(spec.id, "fc/FIX-106-full-delta", "main")

    # Round 0 adds a brand-new test file.
    (wt / "tests" / "test_added_in_r0.py").write_text(
        "from app.service import greet\n\n"
        "def test_strict() -> None:\n"
        '    assert greet("X") == "Hello, X!"\n'
        '    assert greet("Y") == "Hello, Y!"\n',
        encoding="utf-8",
    )
    r0_head = sandbox.commit_all(wt, "test: add round-0 test")

    # Round 1 weakens the Round-0 test.
    (wt / "tests" / "test_added_in_r0.py").write_text(
        "from app.service import greet\n\n"
        "def test_strict() -> None:\n"
        '    assert greet("X") == "Hello, X!"\n',
        encoding="utf-8",
    )
    path = "tests/test_added_in_r0.py"
    if delete:
        (wt / path).unlink()
    r1_head = sandbox.commit_all(wt, "fix: weaken round-0 test")

    captured: list[ReviewRequest] = []

    class _CaptureRunner(AgentRunner):
        def run_coding(
            self,
            request: CodingRequest,
            lessons: list[Lesson],
            *,
            stop_event: object | None = None,
        ) -> CodingResult:
            raise AssertionError("not called")

        def run_review(
            self,
            request: ReviewRequest,
            *,
            stop_event: object | None = None,
        ) -> ReviewResult:
            captured.append(request)
            if request.review_mode == ReviewMode.SKEPTIC_VERIFY:
                return ReviewResult(
                    summary="confirmed",
                    verdicts=[
                        FindingVerificationVerdict(
                            finding_id=f.id, confirmed=True, rationale="Assertion removed"
                        )
                        for f in request.prior_findings
                    ],
                )
            return ReviewResult(
                summary="missing assertion",
                findings=[
                    ReviewFinding(
                        id="weak",
                        run_id=request.run_id,
                        round_num=1,
                        severity=FindingSeverity.MAJOR,
                        category="test_integrity",
                        title="Removed Y assertion",
                        detail="Regression for Y can now pass.",
                        file_path=path,
                        line=5,
                        evidence_trace=f"{path}:5 -> no coverage for Y",
                        changed_anchor=CodeAnchor(
                            side="prev",
                            file_path=path,
                            start_line=5,
                            end_line=5,
                            quote='assert greet("Y") == "Hello, Y!"',
                        ),
                    )
                ],
            )

    orch = ReviewOrchestrator(
        sandbox=sandbox,
        runner=_CaptureRunner(),
        policy=ReviewPolicyConfig(
            scope_policy=ReviewScopePolicy.FULL, skeptic_verifier_mode="blocking_only"
        ),
    )
    cum_boundary = sandbox.check_path_boundaries(wt, base_sha, spec)
    assert cum_boundary.modified_or_deleted_test_files == []

    member = ResolvedCouncilMember(
        runner_kind="codex", model="test", effort=ReasoningEffort.HIGH, source="configured"
    )
    plan = CouncilExecutionPlan(
        trigger=CouncilTriggerReason.PROTECTED_BRANCH,
        effective_mode="blocking",
        seats=2,
        max_parallel_seats=1,
        members=(member, member),
    )
    result = orch.execute_review(
        run_id="run-full-delta",
        stage="converge",
        council_plan=plan if council else None,
        spec=spec,
        worktree_path=wt,
        base_sha=base_sha,
        head_sha=r1_head,
        round_num=1,
        diff_text=sandbox.get_diff(wt, base_sha),
        changed_files=cum_boundary.changed_files,
        prev_head_sha=r0_head,
        boundary_check=cum_boundary,
        test_integrity_mode=IntegrityMode.AUDIT,
    )

    assert not result.passed
    assert any(f.category == "test_integrity" and f.severity.blocks_merge for f in result.findings)
    skeptic = captured[-1]
    assert skeptic.review_mode == ReviewMode.SKEPTIC_VERIFY
    assert skeptic.prev_head_sha == r0_head
    assert "# Incremental Delta Diff" in skeptic.diff_text
    removed = '-    assert greet("Y") == "Hello, Y!"'
    assert removed in skeptic.diff_text
    assert len(captured) == (3 if council else 2)
    for seat in captured[:-1]:
        assert removed in build_review_prompt(seat, allow_shell_inspection=False)
    req = captured[0]
    assert req.prev_head_sha == r0_head
    assert req.boundary_check is not None
    assert "tests/test_added_in_r0.py" in req.boundary_check.modified_or_deleted_test_files
    assert any(entry.path == "tests/test_added_in_r0.py" for entry in req.delta_diff_manifest)
    prompt = build_review_prompt(req)
    assert "tests/test_added_in_r0.py" in prompt
    assert "incremental delta from the previous pinned head" in prompt


def test_ignored_submodules_and_protected_symlinks_are_not_waivable(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_repo(repo)
    sandbox = GitWorktreeSandbox(repo, protected_paths=["secrets/"])
    spec = SpecContract(id="FIX-107", title="Links", kind=SpecKind.FIX, target_branch="main")
    (repo / "secrets").mkdir()
    link = repo / "secrets/link"
    link.symlink_to("../app/service.py")
    added = sandbox.commit_all(repo, "add internal symlink")
    for start in (base, added):
        check = sandbox.check_path_boundaries(repo, start, spec)
        assert not check.waivable
        assert BoundaryNonWaivableReason.UNSUPPORTED_GIT_ENTRY in check.nonwaivable_reasons
        if start == base:
            link.unlink()
            sandbox.commit_all(repo, "delete internal symlink")
    _git(repo, "config", "diff.ignoreSubmodules", "all")
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{base},module")
    _git(repo, "commit", "-m", "add gitlink")
    head = _git(repo, "rev-parse", "HEAD")
    assert [entry.path for entry in sandbox.get_diff_manifest(repo, base, head)] == ["module"]
    check = sandbox.check_path_boundaries(repo, base, spec)
    assert BoundaryNonWaivableReason.UNSUPPORTED_GIT_ENTRY in check.nonwaivable_reasons


@pytest.mark.parametrize("interrupt", [False, True])
def test_boundary_resume_recovers_remote_claim_and_rejects_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupt: bool
) -> None:
    repo = tmp_path / "repo"
    base = _init_repo(repo)
    remote = tmp_path / "remote.git"
    _git(repo, "init", "--bare", str(remote))
    _git(repo, "remote", "add", "origin", str(remote))
    branch = "fc/FIX-108-claim"
    _git(repo, "push", "origin", f"main:refs/heads/{branch}")
    engine, specs = _build_engine(repo, tmp_path / "state")
    try:
        runtime = engine.runtime
        runtime.config.handoff_mode = HandoffMode.GIT_STATE
        channel = GitStateChannel(repo, single_repo=True)
        runtime.handoff_channel = channel
        specs.create_spec(
            spec_id="FIX-108",
            slug="claim",
            title="Claim",
            kind=SpecKind.FIX,
            target_branch="main",
            allowed_paths=["app/"],
        )
        spec = specs.mark_ready("FIX-108")
        wt, _ = engine.sandbox.prepare_worktree(spec.id, branch, "main")
        (wt / "secrets").mkdir()
        (wt / "secrets/policy").write_text("change")
        head = engine.sandbox.commit_all(wt, "change policy")
        boundary = engine.sandbox.check_path_boundaries(wt, base, spec)
        run = engine.store.create_run(
            RunRecord(
                id="run-claim",
                spec_id=spec.id,
                branch_name=branch,
                target_branch="main",
                stage=RunStage.FULL,
                phase=RunPhase.CODING,
                executor_host=runtime.config.resolved_host_id(),
                base_sha=base,
                head_sha=head,
                worktree_path=str(wt),
            )
        )
        token = "ghp_" + "a" * 36
        runtime.pause_path(
            spec,
            run,
            f"Ignored input: {token}",
            boundary_check=boundary,
            handoff_stage=HandoffStage.CONVERGE,
        )
        assert token not in _git(remote, "log", "-p", "fc/state")
        runtime.config.handoff_mode = HandoffMode.NONE
        with pytest.raises(ValueError, match="handoff mode"):
            engine.request_boundary_approval(spec.id, expected_sha=head)
        runtime.config.handoff_mode = HandoffMode.GIT_STATE
        engine.request_boundary_approval(spec.id, expected_sha=head)

        def plan_resume():
            return engine.planner.collect_plans(
                specs=[spec],
                envelopes_by_id=runtime.read_handoff_envelopes(),
                effective_role=WorkerRole.ALL,
                effective_owner=None,
                normalized_spec_id=spec.id,
            )[0]

        def crash(**kwargs: object) -> None:
            if interrupt:
                raise SystemExit()
            raise sqlite3.OperationalError("simulated COMMIT failure")

        with monkeypatch.context() as patch:
            patch.setattr(engine.store, "claim_boundary_resume", crash)
            with pytest.raises(SystemExit if interrupt else sqlite3.OperationalError):
                engine.claim_spec_run(spec, plan=plan_resume())
        env = channel.get_envelope(None, spec.id, pull_first=True)
        assert env and env.state == (
            HandoffState.CONVERGING if interrupt else HandoffState.NEEDS_HUMAN
        )
        claimed = engine.claim_spec_run(spec, plan=plan_resume())
        assert claimed is not None
        # An external commit and a fetch after claim must not authorize a force push.
        _git(repo, "commit", "--allow-empty", "-m", "external")
        external = _git(repo, "rev-parse", "HEAD")
        _git(repo, "push", "origin", f"HEAD:refs/heads/{branch}")
        _git(repo, "fetch", "origin")
        paused = engine.run_claimed_spec(spec, *claimed)
        assert paused.phase == RunPhase.NEEDS_HUMAN
        assert "drifted" in paused.status_reason
        assert _git(remote, "rev-parse", branch) == external
    finally:
        engine.store.close()
