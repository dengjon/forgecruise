"""Unit & CLI regression tests for FEAT-064 branch policies, merge_after, SPIKE, and backports."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
import yaml
from forgecruise.cli.main import app as cli_app
from forgecruise.config import (
    BranchPolicyRule,
    ConfigError,
    HandoffMode,
    HostAuthConfig,
    HostKind,
    MergeFreshnessPolicy,
    ProjectConfig,
    load_config,
    load_workspace_project_context,
    project_config_path,
    requires_human_approval,
    runtime_db_path,
    save_config,
    specs_root_path,
    validate_branch_policy_for_spec,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.engine._controls import run_convert_spec
from forgecruise.engine._helpers import resolve_merge_strategy
from forgecruise.engine._merge_trial import is_pr_checks_and_approval_ready
from forgecruise.engine._pr_guard import pre_merge_error
from forgecruise.handoff import ClaimConflictError, GitStateChannel
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CheckStatus,
    ControlIntentKind,
    ControlIntentStatus,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    Lesson,
    MergeStrategy,
    NeedsHumanGate,
    PullRequestInfo,
    PullRequestState,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecKind,
    SpecStatus,
    StepKind,
    StepStatus,
    compute_spec_sha,
)
from forgecruise.projections import compute_pending_backports, project_spec_views
from forgecruise.runners.mock import MockRunner, MockScenario
from forgecruise.scheduler import ConcurrentScheduler, ProcessFileLock
from forgecruise.specs import (
    FilesystemSpecStore,
    SpecValidationError,
    parse_spec_markdown,
    render_spec_markdown,
)
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox
from pydantic import ValidationError
from typer.testing import CliRunner


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _create_branch(repo: Path, branch: str, base: str = "main") -> None:
    _git(repo, "branch", branch, base)


def _make_engine(
    repo: Path,
    store: RuntimeStore,
    *,
    cfg: ProjectConfig | None = None,
    runner: MockRunner | None = None,
    host: Any = None,
    sandbox: Any = None,
    handoff_channel: GitStateChannel | None = None,
) -> tuple[WorkflowEngine, FilesystemSpecStore, GitWorktreeSandbox, Any]:
    eff_cfg = cfg or load_config(repo)
    spec_store = FilesystemSpecStore(specs_root_path(repo, eff_cfg), repo_root=repo)
    eff_sandbox = sandbox or GitWorktreeSandbox(repo, protected_paths=eff_cfg.protected_paths)
    eff_host = host or LocalGitAdapter(repo, store)
    eff_runner = runner or MockRunner()
    engine = WorkflowEngine(
        repo_root=repo,
        config=eff_cfg,
        spec_store=spec_store,
        store=store,
        sandbox=eff_sandbox,
        runner=eff_runner,
        host=eff_host,
        handoff_channel=handoff_channel,
    )
    return engine, spec_store, eff_sandbox, eff_host


# ---------------------------------------------------------------------------
# 1. Monotonic Declarative BranchPolicyRule
# ---------------------------------------------------------------------------


def test_branch_policy_fnmatchcase_matching_and_monotonic_protection_floor() -> None:
    cfg = ProjectConfig(
        protected_branches=["main", "release/*"],
        branch_policies=[
            BranchPolicyRule(
                branches=["release/[0-9].*"],
                allowed_kinds=[SpecKind.FIX],
                allow_promotion=False,
                require_human_approval=False,  # Cannot weaken protected_branches floor!
                auto_merge=True,  # Cannot weaken protected_branches floor!
                merge_strategy=MergeStrategy.REBASE,
                promotion_merge_strategy=MergeStrategy.MERGE,
                default_backport_targets=["main"],
            ),
            BranchPolicyRule(
                branches=["release/*"],
                allowed_kinds=[SpecKind.FIX, SpecKind.PERF],
                merge_strategy=MergeStrategy.SQUASH,
            ),
            BranchPolicyRule(
                branches=["staging/*"],
                auto_merge=False,
                merge_strategy=MergeStrategy.MERGE,
            ),
            BranchPolicyRule(
                branches=["qa/*"],
                require_human_approval=True,
            ),
            BranchPolicyRule(
                branches=["*"],
                merge_strategy=MergeStrategy.SQUASH_FF_ONLY,
            ),
        ],
    )

    # First-match wins, character-class, nested, broad, case-sensitive fnmatchcase
    r_num = cfg.match_branch_policy("release/1.0")
    assert r_num is not None and r_num.branches == ["release/[0-9].*"]
    r_alpha = cfg.match_branch_policy("release/alpha/v2")
    assert r_alpha is not None and r_alpha.branches == ["release/*"]
    # Case-sensitive: Release/1.0 misses release/* and hits broad "*"
    r_upper = cfg.match_branch_policy("Release/1.0")
    assert r_upper is not None and r_upper.branches == ["*"]

    # Monotonic protection floor: protected_branches CANNOT be weakened
    assert cfg.is_protected_branch("release/1.0") is True
    assert requires_human_approval(cfg, "release/1.0") is True
    assert requires_human_approval(cfg, "main") is True

    # Non-protected branches can ONLY tighten via require_human_approval or auto_merge=False
    assert cfg.is_protected_branch("staging/s1") is False
    assert requires_human_approval(cfg, "staging/s1") is True
    assert cfg.is_protected_branch("qa/q1") is False
    assert requires_human_approval(cfg, "qa/q1") is True
    assert requires_human_approval(cfg, "feat/normal") is False

    # Protected branch still requires BOTH approved AND CheckStatus.PASSED
    pr_pending_approved = PullRequestInfo(
        number=1,
        url="https://example.test/pr/1",
        branch_name="fc/FIX-001",
        target_branch="release/1.0",
        head_sha="a" * 40,
        state=PullRequestState.OPEN,
        approved=True,
        checks_status=CheckStatus.PENDING,
        mergeable=True,
    )
    pr_passed_unapproved = pr_pending_approved.model_copy(
        update={"approved": False, "checks_status": CheckStatus.PASSED}
    )
    pr_passed_approved = pr_pending_approved.model_copy(
        update={"approved": True, "checks_status": CheckStatus.PASSED}
    )
    from forgecruise.engine._helpers import is_pr_ready_to_merge

    assert is_pr_ready_to_merge(cfg, "release/1.0", pr_pending_approved) is False
    assert is_pr_ready_to_merge(cfg, "release/1.0", pr_passed_unapproved) is False
    assert is_pr_ready_to_merge(cfg, "release/1.0", pr_passed_approved) is True

    # Strategy precedence for normal vs Promotion Specs
    normal_spec = SpecContract(
        id="FIX-001", title="Fix", kind=SpecKind.FIX, target_branch="release/1.0"
    )
    normal_override = normal_spec.model_copy(update={"merge_strategy": MergeStrategy.SQUASH})
    promo_spec = SpecContract(
        id="PROMOTE-001",
        title="Promote",
        kind=SpecKind.FEAT,
        target_branch="release/1.0",
        promote_from="weekly/int",
        spec_review=False,
    )
    promo_on_staging = promo_spec.model_copy(update={"target_branch": "staging/s1"})
    promo_explicit = promo_on_staging.model_copy(update={"merge_strategy": MergeStrategy.REBASE})

    assert resolve_merge_strategy(cfg, normal_spec) == MergeStrategy.REBASE
    assert resolve_merge_strategy(cfg, normal_override) == MergeStrategy.SQUASH
    # Promotion uses promotion_merge_strategy when set, NOT normal rule.merge_strategy
    assert resolve_merge_strategy(cfg, promo_spec) == MergeStrategy.MERGE
    # staging/* sets merge_strategy=MERGE without promotion_merge_strategy -> default promo strategy
    cfg_squash_promo = cfg.model_copy(
        update={"default_promotion_merge_strategy": MergeStrategy.SQUASH}
    )
    assert resolve_merge_strategy(cfg_squash_promo, promo_on_staging) == MergeStrategy.SQUASH
    assert resolve_merge_strategy(cfg_squash_promo, promo_explicit) == MergeStrategy.REBASE


def test_branch_policy_default_backport_targets_rejects_globs_and_workspace_inheritance(
    tmp_path: Path, temp_repo: Path
) -> None:
    with pytest.raises(ValidationError, match="default_backport_targets"):
        BranchPolicyRule(branches=["main"], default_backport_targets=["release/*"])

    # Workspace inheritance (flat/defaults) + list replacement as a unit
    ws_root = tmp_path / "ws"
    (ws_root / ".forgecruise").mkdir(parents=True)
    (ws_root / ".forgecruise" / "workspace.yaml").write_text(
        yaml.safe_dump(
            {
                "projects_dir": "projects",
                "defaults": {
                    "branch_policies": [
                        {
                            "branches": ["release/*"],
                            "allowed_kinds": ["fix"],
                            "default_backport_targets": ["main"],
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    proj_dir = ws_root / "projects" / "svc"
    proj_dir.mkdir(parents=True)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump({"project_name": "svc", "repo_path": str(temp_repo)}),
        encoding="utf-8",
    )
    inherited = load_workspace_project_context(ws_root, "svc", env={})
    assert len(inherited.config.branch_policies) == 1
    assert inherited.config.branch_policies[0].allowed_kinds == [SpecKind.FIX]

    # Project branch_policies replaces workspace list as a unit
    project_config_path(proj_dir).write_text(
        yaml.safe_dump(
            {
                "project_name": "svc",
                "repo_path": str(temp_repo),
                "branch_policies": [{"branches": ["staging/*"], "auto_merge": False}],
            }
        ),
        encoding="utf-8",
    )
    replaced = load_workspace_project_context(ws_root, "svc", env={})
    assert [r.branches for r in replaced.config.branch_policies] == [["staging/*"]]
    assert replaced.config.branch_policies[0].auto_merge is False


def test_branch_policy_auto_merge_false_hold_and_release_external_and_cli(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "staging/auto-hold-1")
    _create_branch(temp_repo, "staging/auto-hold-2")
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_branches": ["main"],
            "branch_policies": [
                BranchPolicyRule(branches=["staging/*"], auto_merge=False),
            ],
        }
    )
    save_config(temp_repo, cfg)
    engine, spec_store, _, host = _make_engine(temp_repo, runtime_store, cfg=cfg)

    # Case A: Release via `pr approve` (`run_approve_pr`)
    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="hold-cli",
        title="Manual hold released by pr approve",
        target_branch="staging/auto-hold-1",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(s1.id, config=cfg)
    r1 = engine.tick(spec_id=s1.id)[0]
    assert r1.phase == RunPhase.NEEDS_HUMAN
    assert r1.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert r1.pr_number is not None
    assert r1.suggested_cli is not None and "pr approve" in r1.suggested_cli

    # `is_pr_checks_and_approval_ready` agrees
    pr1 = host.get_pull_request(branch_name=r1.branch_name, pr_number=r1.pr_number)
    assert pr1 is not None
    assert is_pr_checks_and_approval_ready(engine.runtime, s1.target_branch, pr1) is False

    approved_r1 = engine.approve_pr(s1.id, approver="alice")
    assert approved_r1.phase == RunPhase.MERGED

    # Case B: Release via external host approval + `poll_approved_prs`
    s2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="hold-ext",
        title="Manual hold released by external PR approval",
        target_branch="staging/auto-hold-2",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(s2.id, config=cfg)
    r2 = engine.tick(spec_id=s2.id)[0]
    assert r2.phase == RunPhase.NEEDS_HUMAN
    assert r2.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert r2.pr_number is not None

    host.approve_pull_request(pr_number=r2.pr_number, approver="bob")
    polled = engine.poll_approved_prs(spec_id=s2.id)
    assert len(polled) == 1
    assert polled[0].phase == RunPhase.MERGED


@pytest.mark.parametrize("host", list(HostKind))
def test_squash_ff_only_preflight(
    temp_repo: Path, runtime_store: RuntimeStore, host: HostKind
) -> None:
    strategy = MergeStrategy.SQUASH_FF_ONLY
    cfg = ProjectConfig(host=host, repo_url="https://bitbucket.org/org/repo.git")
    for update in (
        {"default_merge_strategy": strategy},
        {"default_promotion_merge_strategy": strategy},
        {"branch_policies": [BranchPolicyRule(branches=["*"], merge_strategy=strategy)]},
        {"branch_policies": [BranchPolicyRule(branches=["*"], promotion_merge_strategy=strategy)]},
    ):
        save_config(temp_repo, cfg.model_copy(update=update))
        with pytest.raises(ConfigError, match="squash_ff_only"):
            load_config(temp_repo, env={})

    engine, specs, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg)
    spec = specs.create_spec(kind=SpecKind.FIX, slug="ff-only", title="FF", merge_strategy=strategy)
    with pytest.raises(SpecValidationError, match="squash_ff_only"):
        specs.mark_ready(spec.id, config=cfg)
    ready = specs.set_status(spec.id, SpecStatus.READY)
    assert engine.select_dispatchable_specs(max_slots=1)[0] == []
    for execute in (engine.dispatch_spec, engine.execute_spec):
        with pytest.raises(ValueError, match="squash_ff_only"):
            execute(ready)
    assert runtime_store.get_latest_run_for_spec(spec.id) is None

    server = ProjectConfig(
        host=HostKind.BITBUCKET,
        host_auth=HostAuthConfig(provider="bitbucket", flavor="server"),
        default_merge_strategy=strategy,
    )
    save_config(temp_repo, server)
    assert validate_branch_policy_for_spec(load_config(temp_repo, env={}), ready) is None
    # A mismatched local adapter must still refuse the strategy before cleanup.
    engine, _, _, _ = _make_engine(temp_repo, runtime_store, cfg=server)
    assert engine.select_dispatchable_specs(max_slots=1)[0] == []
    from forgecruise.engine._merge_trial import execute_merge_step_in_lock

    cleanup = Mock()
    _, _, error, _ = execute_merge_step_in_lock(
        engine.runtime,
        spec=ready,
        run=Mock(),
        pr_number=1,
        step_round=0,
        cur_target_sha="a" * 40,
        strategy=strategy,
        cleanup_worktrees=cleanup,
    )
    assert error and "squash_ff_only" in error
    cleanup.assert_not_called()


def test_strategy_checks_follow_target_origin(temp_repo: Path, git_repo_factory: Any) -> None:
    target = git_repo_factory(temp_repo.parent / "target")
    _git(temp_repo, "remote", "add", "origin", "https://bitbucket.org/org/control.git")
    _git(target, "remote", "add", "origin", "ssh://git@server.example.test/team/project.git")
    cfg = ProjectConfig(host=HostKind.BITBUCKET, repo_path=str(target))
    save_config(temp_repo, cfg)
    spec = SpecContract(
        id="FIX-001", title="FF", kind=SpecKind.FIX, merge_strategy=MergeStrategy.SQUASH_FF_ONLY
    )
    assert validate_branch_policy_for_spec(load_config(temp_repo, env={}), spec) is None
    cloud = load_config(temp_repo, env={"FORGECRUISE_REPO_PATH": str(temp_repo)})
    assert "squash_ff_only" in (validate_branch_policy_for_spec(cloud, spec) or "")
    assert "_bitbucket_root" not in cloud.model_dump()


def test_claim_and_batch_retarget_validate_policy_before_writes(
    temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_config(temp_repo)
    cfg.branch_policies = [
        BranchPolicyRule(
            branches=["release/*"], allowed_kinds=[SpecKind.FIX], allow_promotion=False
        )
    ]
    save_config(temp_repo, cfg)
    store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    fix = store.create_spec(kind=SpecKind.FIX, slug="allowed")
    feat = store.create_spec(kind=SpecKind.FEAT, slug="blocked", spec_review=False)
    for spec in (fix, feat):
        store.mark_ready(spec.id, config=cfg)
    cli = CliRunner()
    opts = ["--path", str(temp_repo), "--json"]
    result = cli.invoke(
        cli_app, ["spec", "retarget", fix.id, feat.id, "--target-branch", "release/1", *opts]
    )
    assert result.exit_code == 1 and "does not allow kind" in result.stdout
    assert all(store.get_spec(s.id).target_branch == "main" for s in (fix, feat))

    publish = Mock()
    monkeypatch.setattr(GitStateChannel, "claim_spec", publish)
    promo = store.create_promotion_spec(
        promote_from="weekly/int", target_branch="release/1", spec_review=False
    )
    for candidate, error in (
        (feat.model_copy(update={"target_branch": "release/1"}), "does not allow kind"),
        (fix.model_copy(update={"merge_strategy": MergeStrategy.SQUASH_FF_ONLY}), "squash_ff_only"),
        (promo, "allow_promotion"),
    ):
        store.save_spec(candidate.model_copy(update={"status": SpecStatus.READY}))
        claim = cli.invoke(cli_app, ["spec", "claim", candidate.id, *opts])
        assert claim.exit_code == 1 and error in claim.stdout
    publish.assert_not_called()


def test_branch_policy_allowed_kinds_and_allow_promotion_enforced_everywhere(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "release/1.0")
    _create_branch(temp_repo, "weekly/int")
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_branches": [],
            "branch_policies": [
                BranchPolicyRule(
                    branches=["release/*"],
                    allowed_kinds=[SpecKind.FIX],
                    allow_promotion=False,
                )
            ],
        }
    )
    save_config(temp_repo, cfg)
    engine, spec_store, _, host = _make_engine(temp_repo, runtime_store, cfg=cfg)

    # Disallowed kind `feat` on release/1.0
    feat = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="disallowed-feat",
        title="Feature not allowed on release branch",
        target_branch="release/1.0",
        spec_review=False,
        allowed_paths=["app/"],
    )
    issues = spec_store.check_spec(feat.id, config=cfg)
    assert any("does not allow kind 'feat'" in issue for issue in issues)
    with pytest.raises(SpecValidationError, match="does not allow kind"):
        spec_store.mark_ready(feat.id, config=cfg)

    # Even if spec.md was hand-edited to status: ready, WorkPlanner refuses to dispatch
    feat_ready = spec_store.save_spec(feat.model_copy(update={"status": SpecStatus.READY}))
    plans, _ = engine.planner.select_dispatchable_plans(max_slots=4)
    assert all(p.spec.id != feat_ready.id for p in plans)
    assert engine.tick(spec_id=feat_ready.id) == []

    for execute in (engine.dispatch_spec, engine.execute_spec):
        with pytest.raises(ValueError, match="does not allow kind"):
            execute(feat_ready)
    assert runtime_store.get_latest_run_for_spec(feat_ready.id) is None

    # Fail-closed inside MergeQueue.land() even if invoked directly
    dummy_run = runtime_store.create_run(
        RunRecord(
            id=runtime_store.next_run_id(),
            spec_id=feat_ready.id,
            phase=RunPhase.VERIFYING,
            branch_name=f"fc/{feat_ready.id}-{feat_ready.slug}",
            target_branch="release/1.0",
            head_sha=_git(temp_repo, "rev-parse", "HEAD"),
        )
    )
    dummy_pr = PullRequestInfo(
        number=99,
        url="https://example.test/pr/99",
        branch_name=dummy_run.branch_name,
        target_branch="release/1.0",
        head_sha=dummy_run.head_sha or "",
        state=PullRequestState.OPEN,
        approved=True,
        checks_status=CheckStatus.PASSED,
        mergeable=True,
    )
    land_out = engine.merge_queue.land(feat_ready, dummy_run, dummy_pr)
    assert land_out.merged is False
    assert land_out.run.phase == RunPhase.NEEDS_HUMAN
    assert "does not allow kind" in land_out.run.status_reason

    # Disallowed Promotion (`allow_promotion: false`) on release/1.0
    member = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="int-fix",
        title="Member fix on weekly/int",
        target_branch="weekly/int",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(member.id, config=cfg)
    assert engine.tick(spec_id=member.id)[0].phase == RunPhase.MERGED

    promo = spec_store.create_promotion_spec(
        promote_from="weekly/int",
        target_branch="release/1.0",
    )
    assert validate_branch_policy_for_spec(cfg, promo) is not None
    with pytest.raises(SpecValidationError, match="forbids Promotion Specs"):
        spec_store.mark_ready(promo.id, config=cfg)

    promo_ready = spec_store.save_spec(promo.model_copy(update={"status": SpecStatus.READY}))
    assert (
        engine.promotion.is_promotion_drained(
            promo_ready, spec_store.list_specs(include_archived=True)
        )
        is False
    )
    with pytest.raises(ValueError, match="allow_promotion"):
        engine.dispatch_spec(promo_ready)
    promo_run = engine.execute_promotion(promo_ready)
    assert promo_run.phase == RunPhase.NEEDS_HUMAN
    assert promo_run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "allow_promotion" in promo_run.status_reason
    assert promo_run.pr_number is None
    _ = host


# ---------------------------------------------------------------------------
# 2. Resumable `merge_after` Parallel Ordering
# ---------------------------------------------------------------------------


def test_merge_after_combined_cycles_and_implicit_promotion_deadlock(temp_repo: Path) -> None:
    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)

    # Self-dependency rejected at model parse
    with pytest.raises(SpecValidationError, match="merge_after"):
        parse_spec_markdown(
            "---\nid: FIX-010\ntitle: Self MA\nkind: fix\n"
            "merge_after: [fix-010]\n---\n\n## Goal\nX\n"
        )

    # Uppercase normalization + dedupe
    parsed = parse_spec_markdown(
        "---\nid: FIX-011\ntitle: Norm\nkind: fix\n"
        "merge_after: [fix-001, FIX-001]\n---\n\n## Goal\nX\n"
    )
    assert parsed.merge_after == ["FIX-001"]

    # Combined depends_on ∪ merge_after cycle: FIX-001 -> FIX-002 -> FIX-001
    s1 = spec_store.create_spec(kind=SpecKind.FIX, slug="a", title="Spec A")
    s2 = spec_store.create_spec(kind=SpecKind.FIX, slug="b", title="Spec B", merge_after=[s1.id])
    spec_store.save_spec(s1.model_copy(update={"depends_on": [s2.id]}))
    issues = spec_store.check_spec(s1.id)
    assert any("Dependency cycle detected" in i for i in issues)

    # Clear cycle, test implicit promotion deadlock (direct and transitive)
    spec_store.save_spec(s1.model_copy(update={"depends_on": []}))
    spec_store.save_spec(s2.model_copy(update={"merge_after": []}))

    promo = spec_store.create_promotion_spec(promote_from="weekly/dl", target_branch="main")
    m_direct = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="dl-direct",
        title="Member merge_after promo",
        target_branch="weekly/dl",
        merge_after=[promo.id],
    )
    dl_issues = spec_store.check_spec(m_direct.id)
    assert any("Implicit promotion deadlock" in i for i in dl_issues)

    # Transitive deadlock: PROMO -> m_direct -> helper -> PROMO
    spec_store.save_spec(m_direct.model_copy(update={"merge_after": []}))
    helper = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="dl-helper",
        title="Helper on main",
        target_branch="main",
        depends_on=[promo.id],
    )
    spec_store.save_spec(m_direct.model_copy(update={"merge_after": [helper.id]}))
    trans_issues = spec_store.check_spec(m_direct.id)
    assert any("Dependency cycle detected" in i for i in trans_issues)

    # Snapshot promotions never wait for branch members, even transitively.
    spec_store.save_spec(promo.model_copy(update={"wait_for_branch_specs": False}))
    assert not spec_store.check_spec(m_direct.id)
    for field in ("depends_on", "merge_after"):
        member = m_direct.model_copy(update={"merge_after": [], field: [promo.id]})
        spec_store.save_spec(member)
        assert not spec_store.check_spec(member.id)


def test_merge_after_parallel_dispatch_resumable_hold_and_poll_freshness_landing(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/ma-order")
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_branches": [],
            "merge_freshness_policy": MergeFreshnessPolicy.TRIAL_MERGE_VERIFY,
        }
    )
    save_config(temp_repo, cfg)
    runner = MockRunner(
        {
            "FIX-001": MockScenario(initial_files={"app/first.py": "FIRST = 1\n"}),
            "FIX-002": MockScenario(initial_files={"app/second.py": "SECOND = 2\n"}),
        }
    )
    trial_verify_calls: list[str] = []

    class _TrackingSandbox(GitWorktreeSandbox):
        def run_verify_with_trial_merge(
            self, worktree_path: Path, target_branch: str, verify_cmd: str, **kwargs: Any
        ) -> Any:
            trial_verify_calls.append(target_branch)
            return super().run_verify_with_trial_merge(
                worktree_path, target_branch, verify_cmd, **kwargs
            )

        def run_detached_trial_merge_verify(
            self,
            head_sha: str,
            target_sha: str,
            target_branch: str,
            verify_cmd: str,
            **kwargs: Any,
        ) -> Any:
            trial_verify_calls.append(target_branch)
            return super().run_detached_trial_merge_verify(
                head_sha, target_sha, target_branch, verify_cmd, **kwargs
            )

    sandbox = _TrackingSandbox(temp_repo, protected_paths=cfg.protected_paths)
    engine, spec_store, _, host = _make_engine(
        temp_repo, runtime_store, cfg=cfg, runner=runner, sandbox=sandbox
    )

    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="upstream",
        title="Upstream spec",
        target_branch="feat/ma-order",
        allowed_paths=["app/first.py"],
    )
    s2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="downstream",
        title="Downstream merge_after spec",
        target_branch="feat/ma-order",
        merge_after=[s1.id],
        allowed_paths=["app/second.py"],
    )
    spec_store.mark_ready(s1.id)
    spec_store.mark_ready(s2.id)

    # Both s1 and s2 are dispatchable in parallel (merge_after does NOT block dispatch!)
    plans, _ = engine.planner.select_dispatchable_plans(max_slots=4)
    assert {p.spec.id for p in plans} == {s1.id, s2.id}

    # Execute downstream s2 FIRST while s1 is still READY -> codes, verifies, reviews,
    # then pauses cleanly at NEEDS_HUMAN + AWAITING_PR_APPROVAL with merge_after_waiting!
    r2 = engine.tick(spec_id=s2.id)[0]
    assert r2.phase == RunPhase.NEEDS_HUMAN
    assert r2.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert "merge_after_waiting" in r2.status_reason
    assert s1.id in r2.status_reason

    # Verify ordering is sourced strictly from Git contracts (not SQLite specs_index).
    pause_events_before = [
        ev
        for ev in runtime_store.list_events()
        if ev.event_type == "run.needs_human" and ev.spec_id == s2.id
    ]
    assert len(pause_events_before) == 1

    # Calling land() again while blocker set is unchanged suppresses duplicate pause events!
    assert r2.pr_number is not None
    pr2 = host.get_pull_request(branch_name=r2.branch_name, pr_number=r2.pr_number)
    assert pr2 is not None
    repeat_out = engine.merge_queue.land(s2, r2, pr2)
    assert repeat_out.merged is False
    pause_events_after = [
        ev
        for ev in runtime_store.list_events()
        if ev.event_type == "run.needs_human" and ev.spec_id == s2.id
    ]
    assert len(pause_events_after) == 1

    # poll_approved_prs while s1 is unmerged does NOT land s2
    assert engine.poll_approved_prs(spec_id=s2.id) == []

    # Now merge s1 -> advances feat/ma-order!
    r1 = engine.tick(spec_id=s1.id)[0]
    assert r1.phase == RunPhase.MERGED

    # poll_approved_prs now automatically lands s2 with trial-merge freshness verification!
    polled = engine.poll_approved_prs(spec_id=s2.id)
    assert len(polled) == 1
    assert polled[0].phase == RunPhase.MERGED
    assert polled[0].merge_sha is not None
    # Freshness revalidation ran because s1 advanced feat/ma-order!
    reverified_events = [
        ev for ev in runtime_store.list_events() if ev.event_type == "run.merge_reverified"
    ]
    assert len(reverified_events) >= 1


def test_merge_after_closed_prerequisite_holds_fail_closed(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/ma-closed")
    cfg = load_config(temp_repo).model_copy(update={"protected_branches": []})
    save_config(temp_repo, cfg)
    engine, spec_store, _, host = _make_engine(temp_repo, runtime_store, cfg=cfg)

    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="will-close",
        title="Upstream that closes",
        target_branch="feat/ma-closed",
        allowed_paths=["app/a.py"],
    )
    s2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="waits-on-closed",
        title="Downstream waiting on closed",
        target_branch="feat/ma-closed",
        merge_after=[s1.id],
        allowed_paths=["app/b.py"],
    )
    spec_store.mark_ready(s1.id)
    spec_store.mark_ready(s2.id)

    # s2 pauses waiting on s1
    r2 = engine.tick(spec_id=s2.id)[0]
    assert r2.phase == RunPhase.NEEDS_HUMAN
    assert r2.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert "merge_after_waiting" in r2.status_reason

    # Now abort/close s1
    engine.abort_spec(s1.id)
    assert spec_store.get_spec(s1.id).status == SpecStatus.CLOSED

    # poll_approved_prs must NOT silently skip closed prerequisite or merge s2!
    assert engine.poll_approved_prs(spec_id=s2.id) == []
    updated = runtime_store.get_latest_run_for_spec(s2.id)
    assert updated is not None
    assert updated.phase == RunPhase.NEEDS_HUMAN
    assert updated.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert s1.id in updated.status_reason
    assert "closed" in updated.status_reason.lower()

    # Direct MergeQueue.land() also holds fail-closed
    assert updated.pr_number is not None
    pr2 = host.get_pull_request(branch_name=updated.branch_name, pr_number=updated.pr_number)
    assert pr2 is not None
    out = engine.merge_queue.land(s2, updated, pr2)
    assert out.merged is False
    assert "closed" in out.run.status_reason.lower()


def test_pending_merge_after_computed_before_view_filtering(temp_repo: Path) -> None:
    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    s1 = spec_store.create_spec(
        kind=SpecKind.FIX, slug="alice-first", title="Alice first", owner="alice"
    )
    s2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="bob-second",
        title="Bob second",
        owner="bob",
        merge_after=[s1.id],
    )
    all_specs = spec_store.list_specs(include_archived=True)
    views = project_spec_views(
        all_specs,
        latest_runs_by_spec={},
        run_counts_by_spec={},
        spec_updated_by_id={},
    )
    by_id = {v.id: v for v in views}
    assert by_id[s2.id].pending_merge_after == [s1.id]

    # Archive s1 as MERGED and filter CLI `spec list --owner bob --no-include-archived --json`
    spec_store.archive_spec(s1.id)
    cli = CliRunner()
    res = cli.invoke(
        cli_app,
        [
            "spec",
            "list",
            "--path",
            str(temp_repo),
            "--owner",
            "bob",
            "--no-include-archived",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    listed = json.loads(res.stdout)
    assert len(listed) == 1
    assert listed[0]["id"] == s2.id
    # pending_merge_after was computed BEFORE archive/owner filtering -> s1 is MERGED!
    assert listed[0]["pending_merge_after"] == []


# ---------------------------------------------------------------------------
# 3. Non-Mergeable `SpecKind.SPIKE` & Safe Locked Conversion
# ---------------------------------------------------------------------------


def test_spike_model_invariants_and_unconditional_merge_block(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    assert len(NeedsHumanGate) == 5
    assert {g.value for g in NeedsHumanGate} == {
        "spec_review_required",
        "path_boundary_violation",
        "circuit_breaker_tripped",
        "awaiting_pr_approval",
        "research_decision_required",
    }
    assert (
        SpecKind.SPIKE
        not in Lesson(id="LES-001", title="T", cue="C", guidance="G").applies_to_kinds
    )

    # SPIKE cannot be combined with promote_from
    with pytest.raises(ValidationError, match="spike"):
        SpecContract(
            id="PROMOTE-001",
            title="Bad spike promo",
            kind=SpecKind.SPIKE,
            target_branch="main",
            promote_from="weekly/int",
        )

    _create_branch(temp_repo, "feat/spike-exp")
    cfg = load_config(temp_repo).model_copy(update={"protected_branches": []})
    save_config(temp_repo, cfg)

    host_calls: list[str] = []

    class _SpyHost(LocalGitAdapter):
        def approve_pull_request(
            self, *, pr_number: int, approver: str = "engineer"
        ) -> PullRequestInfo:
            host_calls.append("approve_pull_request")
            return super().approve_pull_request(pr_number=pr_number, approver=approver)

        def merge_pull_request(self, **kwargs: Any) -> str:
            host_calls.append("merge_pull_request")
            return super().merge_pull_request(**kwargs)

    host = _SpyHost(temp_repo, runtime_store)
    runner = MockRunner()
    engine, spec_store, _, _ = _make_engine(
        temp_repo, runtime_store, cfg=cfg, runner=runner, host=host
    )

    spike = spec_store.create_spec(
        kind=SpecKind.SPIKE,
        slug="explore-cache",
        title="Timeboxed cache exploration",
        target_branch="feat/spike-exp",
        allowed_paths=["app/"],
    )
    assert spike.spec_review is False
    spec_store.mark_ready(spike.id)

    # Full Coding + Verify + 0-Lessons Review runs, then pauses cleanly at AWAITING_PR_APPROVAL
    r = engine.tick(spec_id=spike.id)[0]
    assert r.phase == RunPhase.NEEDS_HUMAN
    assert r.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert "spec convert" in r.status_reason
    assert "run abort" in r.status_reason
    assert len(runner.review_calls) >= 1
    assert "merge_pull_request" not in host_calls

    # Direct `approve_pr` fails BEFORE any host API call
    host_calls.clear()
    with pytest.raises(ValueError, match="non-mergeable SPIKE"):
        engine.approve_pr(spike.id, approver="alice")
    assert host_calls == []

    # Queued `ControlIntentKind.APPROVE_PR` also fails BEFORE any host API call
    intent = runtime_store.enqueue_intent(
        kind=ControlIntentKind.APPROVE_PR,
        spec_id=spike.id,
        payload={
            "approver": "alice",
            "expected_run_id": r.id,
            "head_sha": r.head_sha,
        },
    )
    scheduler = ConcurrentScheduler(engine, interval=0.05)
    scheduler.run_forever(drain=True, max_dispatches=1)
    settled = runtime_store.get_intent(intent.id)
    assert settled is not None
    assert settled.status == ControlIntentStatus.FAILED
    assert settled.error is not None and "non-mergeable SPIKE" in settled.error
    assert host_calls == []
    assert not runtime_store.list_events_by_types(["daemon.error"])

    # Even if externally approved on host, poll_approved_prs & MergeQueue.land() still block
    assert r.pr_number is not None
    LocalGitAdapter.approve_pull_request(host, pr_number=r.pr_number, approver="external")
    assert engine.poll_approved_prs(spec_id=spike.id) == []
    pr = host.get_pull_request(branch_name=r.branch_name, pr_number=r.pr_number)
    assert pr is not None
    out = engine.merge_queue.land(spike, r, pr)
    assert out.merged is False
    assert "merge_pull_request" not in host_calls


@pytest.mark.parametrize(
    ("kind", "error"),
    [(SpecKind.SPIKE, "non-mergeable SPIKE"), (SpecKind.PERF, "does not allow kind")],
)
def test_rejected_approval_never_fetches_pr(
    temp_repo: Path, runtime_store: RuntimeStore, kind: SpecKind, error: str
) -> None:
    cfg = ProjectConfig(
        branch_policies=[BranchPolicyRule(branches=["main"], allowed_kinds=[SpecKind.FIX])]
    )
    host = Mock(spec=LocalGitAdapter)
    engine, specs, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, host=host)
    spec = specs.create_spec(kind=kind, slug="blocked", title="Blocked", target_branch="main")
    specs.save_spec(spec.model_copy(update={"status": SpecStatus.READY}))
    run = runtime_store.create_run(
        RunRecord(
            id=runtime_store.next_run_id(),
            spec_id=spec.id,
            phase=RunPhase.NEEDS_HUMAN,
            needs_human_gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
            branch_name=f"fc/{spec.id}",
            target_branch=spec.target_branch,
            head_sha="a" * 40,
            pr_number=42,
        )
    )
    with pytest.raises(ValueError, match=error):
        engine.approve_pr(spec.id)
    intent = runtime_store.enqueue_intent(
        kind=ControlIntentKind.APPROVE_PR,
        spec_id=spec.id,
        expected_run_id=run.id,
        head_sha=run.head_sha,
    )
    # Isolate approval from the daemon's independent external-merge reconciliation.
    scheduler = ConcurrentScheduler(engine, worker_role="dispatch", interval=0.05)
    summary = scheduler.run_forever(drain=True, max_dispatches=0)
    assert summary.intents_failed == 1
    settled = runtime_store.get_intent(intent.id)
    assert settled is not None and settled.status == ControlIntentStatus.FAILED
    assert settled.error and error in settled.error
    assert host.method_calls == []
    assert not runtime_store.list_events_by_types(["daemon.error"])


@pytest.mark.parametrize("missing_spec", [False, True], ids=["policy-tightened", "missing-spec"])
def test_interrupted_merge_observes_pr_despite_retained_approval_gate(
    temp_repo: Path, runtime_store: RuntimeStore, missing_spec: bool
) -> None:
    cfg = ProjectConfig(
        branch_policies=[BranchPolicyRule(branches=["main"], allowed_kinds=[SpecKind.FIX])]
    )
    host = Mock(spec=LocalGitAdapter)
    engine, specs, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, host=host)
    if not missing_spec:
        specs.create_spec(spec_id="PERF-001", kind=SpecKind.PERF, slug="interrupted")
    run = runtime_store.create_run(
        RunRecord(
            id=runtime_store.next_run_id(),
            spec_id="PERF-001",
            phase=RunPhase.MERGING,
            lease_expires_at="2000-01-01T00:00:00Z",
            needs_human_gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
            branch_name="fc/PERF-001",
            target_branch="main",
            head_sha="a" * 40,
            pr_number=42,
        )
    )
    host.get_pull_request.return_value = PullRequestInfo(
        number=42,
        url="local://pr/42",
        branch_name=run.branch_name,
        target_branch=run.target_branch,
        head_sha="a" * 40,
        state=PullRequestState.OPEN if missing_spec else PullRequestState.MERGED,
        merge_sha=None if missing_spec else "b" * 40,
    )

    [recovered] = engine.reconcile_interrupted_runs()
    host.get_pull_request.assert_called_once_with(branch_name=run.branch_name, pr_number=42)
    assert recovered.id == run.id
    if missing_spec:
        assert recovered.phase == RunPhase.NEEDS_HUMAN
        assert recovered.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    else:
        assert recovered.phase == RunPhase.MERGED
        assert recovered.merge_sha == "b" * 40
        assert recovered.needs_human_gate is None


@pytest.mark.parametrize("startup", [False, True])
def test_spike_external_merge_records_incident_audit_event(
    temp_repo: Path, runtime_store: RuntimeStore, startup: bool
) -> None:
    _create_branch(temp_repo, "feat/spike-ext")
    cfg = load_config(temp_repo).model_copy(update={"protected_branches": []})
    save_config(temp_repo, cfg)
    engine, spec_store, _, host = _make_engine(temp_repo, runtime_store, cfg=cfg)

    spike = spec_store.create_spec(
        kind=SpecKind.SPIKE,
        slug="ext-merged",
        title="Spike merged externally on host",
        target_branch="feat/spike-ext",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spike.id)
    r = engine.tick(spec_id=spike.id)[0]
    assert r.phase == RunPhase.NEEDS_HUMAN
    assert r.pr_number is not None

    # Simulate external merge directly on Git host outside ForgeCruise
    if r.worktree_path:
        engine.sandbox.cleanup_worktree(Path(r.worktree_path))
    host.merge_pull_request(
        pr_number=r.pr_number,
        target_branch="feat/spike-ext",
        commit_title="external host merge of spike",
    )

    if startup:
        runtime_store.update_run(
            r.model_copy(
                update={
                    "phase": RunPhase.VERIFYING,
                    "lease_expires_at": None,
                    "pr_approved": True,
                    "had_human_intervention": False,
                }
            ),
            preserve_newer_lease=False,
        )
        polled = engine.reconcile_interrupted_runs()
    else:
        polled = engine.poll_approved_prs(spec_id=spike.id)
    assert len(polled) == 1
    assert not polled[0].pr_approved
    assert polled[0].had_human_intervention
    assert polled[0].phase == RunPhase.MERGED
    assert "spike_external_merge_violation" in polled[0].status_reason

    events = runtime_store.list_events()
    violation_events = [ev for ev in events if ev.event_type == "spike_external_merge_violation"]
    assert len(violation_events) == 1
    assert violation_events[0].spec_id == spike.id
    assert not any(ev.event_type == "run.merged" and ev.spec_id == spike.id for ev in events)

    detail = runtime_store.get_run_detail(r.id)
    assert detail is not None
    assert any(
        step.kind == StepKind.MERGE
        and step.status == StepStatus.FAILED
        and step.outcome_code == "spike_external_merge_violation"
        for step in detail.steps
    )


@pytest.mark.parametrize("field", ["depends_on", "merge_after", "backport_of", "status"])
def test_invalid_spike_conversion_preserves_handoff(
    temp_repo: Path, runtime_store: RuntimeStore, field: str
) -> None:
    cfg = load_config(temp_repo).model_copy(update={"handoff_mode": HandoffMode.GIT_STATE})
    store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spike = store.create_spec(
        kind=SpecKind.SPIKE, slug="invalid-conversion", allowed_paths=["app/"]
    )
    value = {"status": SpecStatus.ACTIVE, "backport_of": "FIX-999"}.get(field, ["FIX-999"])
    original = store.save_spec(spike.model_copy(update={field: value}))
    channel = Mock(spec=GitStateChannel)
    with pytest.raises(SpecValidationError, match="active|FIX-999"):
        run_convert_spec(
            spec_store=store,
            store=runtime_store,
            config=cfg,
            spec_id=spike.id,
            to_kind=SpecKind.FIX,
            handoff_channel=channel,
        )
    channel.invalidate_envelope_for_conversion.assert_not_called()
    assert store.get_spec(spike.id) == original
    assert not runtime_store.list_events_by_types(["spec.converted"])


@pytest.mark.parametrize("kind", [SpecKind.FIX, SpecKind.PERF, SpecKind.REFACTOR])
def test_spike_conversion_requires_fresh_explicit_review(temp_repo: Path, kind: SpecKind) -> None:
    store = FilesystemSpecStore(
        specs_root_path(temp_repo, load_config(temp_repo)), repo_root=temp_repo
    )
    spike = store.create_spec(
        kind=SpecKind.SPIKE, slug="reviewed", allowed_paths=["app/"], spec_review=True
    )
    approved = store.approve_spec(spike.id)
    assert approved.spec_approved and approved.status == SpecStatus.READY
    converted, _ = store.convert_spec(spike.id, to_kind=kind)
    assert converted.spec_review and not converted.spec_approved
    assert converted.status == SpecStatus.REVIEW_REQUIRED


def test_conversion_disallows_retained_approval_after_head_change(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    cfg = ProjectConfig(
        protected_branches=[],
        branch_policies=[BranchPolicyRule(branches=["main"], auto_merge=False)],
    )
    engine, specs, _, host = _make_engine(temp_repo, runtime_store, cfg=cfg)
    spike = specs.create_spec(
        kind=SpecKind.SPIKE, slug="retained", title="Retained approval", target_branch="main"
    )
    specs.mark_ready(spike.id, config=cfg)
    branch = f"fc/{spike.id}"
    _create_branch(temp_repo, branch)
    head = _git(temp_repo, "rev-parse", branch)
    pr = host.ensure_pull_request(
        spec=spike, branch_name=branch, target_branch="main", head_sha=head, body="test"
    )
    pr = host.approve_pull_request(pr_number=pr.number, approver="before")
    prior = runtime_store.create_run(
        RunRecord(
            id=runtime_store.next_run_id(),
            spec_id=spike.id,
            phase=RunPhase.ABORTED,
            branch_name=branch,
            target_branch="main",
            head_sha="a" * 40,
            pr_number=pr.number,
        )
    )
    # The last SPIKE retry aborted before publishing anything.
    runtime_store.create_run(
        prior.model_copy(
            update={"id": runtime_store.next_run_id(), "pr_number": None, "head_sha": None}
        )
    )
    converted, payload = run_convert_spec(
        spec_store=specs, store=runtime_store, config=cfg, spec_id=spike.id, to_kind=SpecKind.FIX
    )
    assert payload["invalidated_pr_number"] == pr.number
    assert payload["invalidated_head_sha"] == prior.head_sha
    # The host still reports APPROVED on the same PR after the converted run pushes H2.
    run = runtime_store.create_run(
        prior.model_copy(
            update={
                "id": runtime_store.next_run_id(),
                "head_sha": head,
                "phase": RunPhase.VERIFYING,
            }
        )
    )
    assert pr.approved and pr.head_sha == run.head_sha
    held = engine.merge_queue.land(converted, run, pr)
    assert not held.merged and "invalidated" in held.run.status_reason
    assert engine.poll_approved_prs(spec_id=spike.id) == []
    assert "predates" in (pre_merge_error(engine.runtime, converted, run, pr.number, pr) or "")
    for number, sha in [(pr.number, prior.head_sha), (pr.number, None), (pr.number + 1, head)]:
        runtime_store.append_event(
            "pr.approved",
            "Unrelated approval",
            spec_id=spike.id,
            payload={"pr_number": number, "head_sha": sha},
        )
        assert engine.runtime.has_stale_spike_approval(converted, run, pr)
    runtime_store.append_event(
        "pr.approved",
        "Fresh approval",
        spec_id=spike.id,
        payload={"pr_number": pr.number, "head_sha": head},
    )
    assert pre_merge_error(engine.runtime, converted, run, pr.number, pr) is None


def test_spike_convert_locking_policy_handoff_and_evidence_invalidation(
    tmp_path: Path, git_repo_factory: Any
) -> None:
    bare = tmp_path / "bare.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    repo = git_repo_factory(tmp_path / "repo")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")
    _create_branch(repo, "release/2.0")
    _git(repo, "push", "-u", "origin", "release/2.0")

    cfg = ProjectConfig(
        project_name="conv-app",
        default_branch="main",
        protected_branches=["main", "release/*"],
        branch_policies=[
            BranchPolicyRule(branches=["release/*"], allowed_kinds=[SpecKind.FIX, SpecKind.SPIKE])
        ],
        handoff_mode=HandoffMode.GIT_STATE,
    )
    save_config(repo, cfg)
    channel = GitStateChannel(repo, single_repo=True)
    cli = CliRunner()

    with RuntimeStore(runtime_db_path(repo)) as store:
        runner = MockRunner()
        engine, spec_store, _, host = _make_engine(
            repo, store, cfg=cfg, runner=runner, handoff_channel=channel
        )
        spike = spec_store.create_spec(
            kind=SpecKind.SPIKE,
            slug="conv-target",
            title="Convertible spike",
            target_branch="release/2.0",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(spike.id, config=cfg)

        r1 = engine.tick(spec_id=spike.id)[0]
        assert r1.phase == RunPhase.NEEDS_HUMAN
        assert r1.pr_number is not None
        # Pre-approve SPIKE PR externally on host before conversion
        host.approve_pull_request(pr_number=r1.pr_number, approver="pre-conv-approver")
        old_sha = compute_spec_sha(spec_store.get_spec(spike.id))
        assert channel.get_envelope(None, spike.id) is not None

        # 1. Refuse conversion when target kind violates branch_policies (feat on release/*)
        bad_pol = cli.invoke(
            cli_app,
            ["spec", "convert", spike.id, "--to", "feat", "--path", str(repo), "--json"],
        )
        assert bad_pol.exit_code == 1
        assert "does not allow kind" in bad_pol.output

        # 2. Refuse conversion while daemon/orchestrator holds orchestrator.lock
        orch_lock = repo / ".forgecruise" / "state" / "orchestrator.lock"
        with ProcessFileLock(orch_lock, mode="daemon", scope="project:conv-app"):
            locked_res = cli.invoke(
                cli_app,
                ["spec", "convert", spike.id, "--to", "fix", "--path", str(repo), "--json"],
            )
            assert locked_res.exit_code == 1
            assert "daemon" in locked_res.output.lower() or "lock" in locked_res.output.lower()

        # 3. Refuse conversion while an active in-flight run holds the Spec
        store.update_run(r1.model_copy(update={"phase": RunPhase.CODING}))
        active_res = cli.invoke(
            cli_app,
            ["spec", "convert", spike.id, "--to", "fix", "--path", str(repo), "--json"],
        )
        assert active_res.exit_code == 1
        assert "active in-flight run" in active_res.output.lower()
        store.update_run(r1)  # restore NEEDS_HUMAN

        # 4. Refuse conversion while unexpired active fc/state claim holds the Spec
        orig_env = channel.get_envelope(None, spike.id)
        assert orig_env is not None
        active_env = HandoffEnvelope(
            project_id="conv-app",
            spec_id=spike.id,
            spec_sha=old_sha,
            executor_host="remote-worker",
            stage=HandoffStage.CONVERGE,
            state=HandoffState.CONVERGING,
            branch_name=r1.branch_name,
            head_sha=r1.head_sha,
        )
        channel.claim_spec(active_env, allow_same_host_reclaim=False)
        remote_claim_res = cli.invoke(
            cli_app,
            ["spec", "convert", spike.id, "--to", "fix", "--path", str(repo), "--json"],
        )
        assert remote_claim_res.exit_code == 1
        assert "active fc/state claim" in remote_claim_res.output.lower()
        with pytest.raises(ClaimConflictError):
            channel.invalidate_envelope_for_conversion(None, spike.id, expected_spec_sha=old_sha)
        # Restore paused NEEDS_HUMAN envelope -> conversion now succeeds and clears it
        channel.publish_envelope(
            active_env.model_copy(
                update={
                    "state": HandoffState.NEEDS_HUMAN,
                    "gate": NeedsHumanGate.AWAITING_PR_APPROVAL,
                    "reason": "Paused spike",
                }
            )
        )

        # Perform actual safe conversion SPIKE -> fix
        conv_res = cli.invoke(
            cli_app,
            ["spec", "convert", spike.id, "--to", "fix", "--path", str(repo), "--json"],
        )
        assert conv_res.exit_code == 0, conv_res.output
        conv_data = json.loads(conv_res.stdout)
        assert conv_data["kind"] == "fix"
        assert conv_data["conversion"]["old_spec_sha"] == old_sha
        assert conv_data["conversion"]["new_spec_sha"] != old_sha
        assert conv_data["conversion"]["handoff_cleared"] is True
        # fc/state envelope was invalidated!
        assert channel.get_envelope(None, spike.id) is None

        # 5. Converted Spec MUST undergo fresh Verification + 0-Lessons Review AND cannot reuse
        # pre-conversion SPIKE PR approval on protected branch release/2.0!
        runner.review_calls.clear()
        r2 = engine.tick(spec_id=spike.id)[0]
        assert len(runner.review_calls) >= 1  # Fresh 0-lessons review ran!
        assert r2.phase == RunPhase.NEEDS_HUMAN
        assert r2.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert "invalidated" in r2.status_reason.lower() or "fresh" in r2.status_reason.lower()

        # An independent polling host has no local approval event. Check the receipt
        # while the pause still exists, before landing clears the envelope.
        from unittest.mock import patch

        original_land = engine.merge_queue.land

        def land_after_remote_check(
            spec: SpecContract, run: RunRecord, pr: PullRequestInfo, **kwargs: Any
        ) -> Any:
            with RuntimeStore(tmp_path / "poller.db") as other:
                poller, _, _, _ = _make_engine(repo, other, cfg=cfg, handoff_channel=channel)
                assert not poller.runtime.has_stale_spike_approval(spec, run, pr)
                changed = run.model_copy(update={"head_sha": "c" * 40})
                assert poller.runtime.has_stale_spike_approval(
                    spec, changed, pr.model_copy(update={"head_sha": changed.head_sha})
                )
            return original_land(spec, run, pr, **kwargs)

        # Fresh post-conversion approval allows clean landing!
        with patch.object(engine.merge_queue, "land", side_effect=land_after_remote_check) as land:
            landed = engine.approve_pr(spike.id, approver="post-conv-approver")
            land.assert_called_once()
        assert landed.phase == RunPhase.MERGED

        # 6. Converting a SPIKE to `feat` enforces spec_review=True & review_required
        spike2 = spec_store.create_spec(
            kind=SpecKind.SPIKE,
            slug="to-feat",
            title="Convert to feat",
            target_branch="main",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(spike2.id, config=cfg)
        feat_res = cli.invoke(
            cli_app,
            ["spec", "convert", spike2.id, "--to", "feat", "--path", str(repo), "--json"],
        )
        assert feat_res.exit_code == 0, feat_res.output
        feat_data = json.loads(feat_res.stdout)
        assert feat_data["kind"] == "feat"
        assert feat_data["spec_review"] is True
        assert feat_data["spec_approved"] is False
        assert feat_data["status"] == "review_required"


# ---------------------------------------------------------------------------
# 4. Golden Legacy `spec_sha` Stability & Git-Native Backport Tracking
# ---------------------------------------------------------------------------


def test_golden_legacy_spec_sha_stability_and_new_fields_affect_digest() -> None:
    legacy_spec = SpecContract(
        id="FIX-001",
        slug="legacy-sha",
        title="Legacy spec stability",
        kind=SpecKind.FIX,
        status=SpecStatus.READY,
        target_branch="main",
        depends_on=[],
        spec_review=False,
        spec_approved=False,
        allowed_paths=["app/"],
        body_markdown="## Goal\nVerify stable SHA.\n",
    )
    # Expected digest from exact legacy payload (excluding empty new fields)
    import hashlib

    legacy_fm = legacy_spec.to_frontmatter().model_dump(
        mode="json",
        exclude={
            "fast_verify_cmd",
            "coding_model",
            "coding_effort",
            "review_model",
            "review_effort",
            "merge_after",
            "backport_targets",
            "backport_of",
        },
    )
    expected_legacy_sha = hashlib.sha256(
        json.dumps(
            {"frontmatter": legacy_fm, "body": legacy_spec.body_markdown.strip()},
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    assert compute_spec_sha(legacy_spec) == expected_legacy_sha

    # Populating any of merge_after, backport_targets, or backport_of MUST change spec_sha
    assert (
        compute_spec_sha(legacy_spec.model_copy(update={"merge_after": ["FIX-002"]}))
        != expected_legacy_sha
    )
    assert (
        compute_spec_sha(legacy_spec.model_copy(update={"backport_targets": ["release/1.0"]}))
        != expected_legacy_sha
    )
    assert (
        compute_spec_sha(legacy_spec.model_copy(update={"backport_of": "FIX-002"}))
        != expected_legacy_sha
    )

    # Roundtrip markdown preserves populated fields and omits empty ones
    populated = legacy_spec.model_copy(
        update={
            "merge_after": ["FIX-002"],
            "backport_targets": ["release/1.0"],
            "backport_of": "FIX-003",
        }
    )
    rendered_legacy = render_spec_markdown(legacy_spec)
    assert "merge_after" not in rendered_legacy
    assert "backport_targets" not in rendered_legacy
    assert "backport_of" not in rendered_legacy
    reparsed = parse_spec_markdown(render_spec_markdown(populated), slug=populated.slug)
    assert reparsed.merge_after == ["FIX-002"]
    assert reparsed.backport_targets == ["release/1.0"]
    assert reparsed.backport_of == "FIX-003"


@pytest.mark.parametrize("targets", [[], ["release/2.0"]])
def test_backport_of_skips_reverse_defaults(temp_repo: Path, targets: list[str]) -> None:
    cfg = load_config(temp_repo)
    cfg.branch_policies = [
        BranchPolicyRule(branches=["main"], default_backport_targets=["release/1.0"]),
        BranchPolicyRule(branches=["release/*"], default_backport_targets=["main"]),
    ]
    save_config(temp_repo, cfg)
    specs = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    source = specs.create_spec(kind=SpecKind.FIX, slug="original", title="Original")
    args = [
        "spec",
        "new",
        "fix",
        "bp",
        "--target-branch",
        "release/1.0",
        "--backport-of",
        source.id,
        "--path",
        str(temp_repo),
        "--json",
    ]
    if targets:
        args.extend(["--backport-target", targets[0]])
    result = CliRunner().invoke(cli_app, args)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["backport_targets"] == targets


def test_backports_auto_populate_no_default_and_merged_only_tracking(temp_repo: Path) -> None:
    cfg = load_config(temp_repo).model_copy(
        update={
            "branch_policies": [
                BranchPolicyRule(
                    branches=["main"],
                    default_backport_targets=["release/1.0", "release/2.0"],
                )
            ]
        }
    )
    save_config(temp_repo, cfg)
    cli = CliRunner()

    # 1. Auto-populates default_backport_targets from matching rule
    res1 = cli.invoke(
        cli_app,
        ["spec", "new", "fix", "auto-bp", "--path", str(temp_repo), "--json"],
    )
    assert res1.exit_code == 0, res1.output
    s1 = json.loads(res1.stdout)
    assert s1["backport_targets"] == ["release/1.0", "release/2.0"]

    # 2. --no-default-backports suppresses default_backport_targets
    res2 = cli.invoke(
        cli_app,
        [
            "spec",
            "new",
            "fix",
            "no-default-bp",
            "--no-default-backports",
            "--path",
            str(temp_repo),
            "--json",
        ],
    )
    assert res2.exit_code == 0, res2.output
    assert json.loads(res2.stdout)["backport_targets"] == []

    # 3. Explicit --backport-target overrides default_backport_targets
    res3 = cli.invoke(
        cli_app,
        [
            "spec",
            "new",
            "fix",
            "explicit-bp",
            "--backport-target",
            "release/3.0",
            "--merge-after",
            s1["id"],
            "--path",
            str(temp_repo),
            "--json",
        ],
    )
    assert res3.exit_code == 0, res3.output
    s3 = json.loads(res3.stdout)
    assert s3["backport_targets"] == ["release/3.0"]
    assert s3["merge_after"] == [s1["id"]]

    # Unmerged source specs produce ZERO pending backports
    bp_empty = cli.invoke(cli_app, ["spec", "backports", "--path", str(temp_repo), "--json"])
    assert bp_empty.exit_code == 0
    assert json.loads(bp_empty.stdout) == []

    # Mark s1 as MERGED (archived) -> now 2 pending backports (release/1.0, release/2.0)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spec_store.archive_spec(s1["id"])

    # Create a draft backport for release/1.0 (unmerged) and a closed backport for release/2.0
    bp_r1_res = cli.invoke(
        cli_app,
        [
            "spec",
            "new",
            "fix",
            "bp-r1",
            "--target-branch",
            "release/1.0",
            "--backport-of",
            s1["id"],
            "--no-default-backports",
            "--path",
            str(temp_repo),
            "--json",
        ],
    )
    assert bp_r1_res.exit_code == 0, bp_r1_res.output
    bp_r1_id = json.loads(bp_r1_res.stdout)["id"]

    bp_r2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="bp-r2-closed",
        title="Closed backport attempt",
        target_branch="release/2.0",
        backport_of=s1["id"],
    )
    spec_store.set_status(bp_r2.id, SpecStatus.CLOSED)

    # Neither draft nor closed backport clears pending status!
    bp_res = cli.invoke(cli_app, ["spec", "backports", "--path", str(temp_repo), "--json"])
    assert bp_res.exit_code == 0, bp_res.output
    pending = json.loads(bp_res.stdout)
    assert [(item["source_spec_id"], item["target_branch"]) for item in pending] == [
        (s1["id"], "release/1.0"),
        (s1["id"], "release/2.0"),
    ]
    assert pending[0]["in_progress_spec_ids"] == [bp_r1_id]
    assert pending[1]["in_progress_spec_ids"] == []

    # Archive bp_r1 as MERGED -> release/1.0 is cleared, ONLY release/2.0 remains pending!
    spec_store.archive_spec(bp_r1_id)
    pending_after = compute_pending_backports(spec_store.list_specs(include_archived=True))
    assert [(item.source_spec_id, item.target_branch) for item in pending_after] == [
        (s1["id"], "release/2.0")
    ]


# ---------------------------------------------------------------------------
# 5. Auto-Fix Round 1 Regressions (Locking, Converge Policy, Gate #4 Reason)
# ---------------------------------------------------------------------------


def test_spec_convert_multi_project_holds_scheduler_lock_across_conversion(
    tmp_path: Path, temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multi-project `spec convert` uses `.forgecruise/state/scheduler.lock` and holds all locks."""
    import importlib

    cli_main = importlib.import_module("forgecruise.cli.main")

    ws_root = tmp_path / "mp-ws"
    (ws_root / ".forgecruise").mkdir(parents=True)
    (ws_root / ".forgecruise" / "workspace.yaml").write_text(
        yaml.safe_dump({"projects_dir": "projects"}), encoding="utf-8"
    )
    proj_dir = ws_root / "projects" / "svc"
    proj_dir.mkdir(parents=True)
    project_config_path(proj_dir).write_text(
        yaml.safe_dump({"project_name": "svc", "repo_path": str(temp_repo)}),
        encoding="utf-8",
    )
    ctx = load_workspace_project_context(ws_root, "svc", env={})
    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    spike = spec_store.create_spec(
        kind=SpecKind.SPIKE,
        slug="mp-lock-check",
        title="Multi-project locked conversion",
        target_branch="main",
    )
    spec_store.mark_ready(spike.id)

    cli = CliRunner()
    scheduler_lock = ws_root / ".forgecruise" / "state" / "scheduler.lock"
    orch_lock = ctx.state_dir / "orchestrator.lock"
    specs_lock = ctx.state_dir / "specs.lock"

    # 1. Refuses conversion when WorkspaceDaemon holds `scheduler.lock`
    with ProcessFileLock(scheduler_lock, mode="workspace_daemon", scope="workspace:mp-ws"):
        blocked = cli.invoke(
            cli_app,
            [
                "spec",
                "convert",
                spike.id,
                "--to",
                "fix",
                "--path",
                str(ws_root),
                "--project",
                "svc",
                "--json",
            ],
        )
        assert blocked.exit_code == 1
        assert "workspace daemon" in blocked.output.lower()
    # Never creates stray `workspace-daemon.lock`
    assert not (ws_root / ".forgecruise" / "state" / "workspace-daemon.lock").exists()

    # 2. Holds scheduler.lock, orchestrator.lock, AND specs.lock across `run_convert_spec(...)`
    orig_convert = cli_main.run_convert_spec
    observed_locks: dict[str, bool] = {}

    def _spy_convert(**kwargs: Any) -> Any:
        for name, lpath in (
            ("scheduler", scheduler_lock),
            ("orchestrator", orch_lock),
            ("specs", specs_lock),
        ):
            with ProcessFileLock(lpath, mode="probe", skip_if_locked=True, scope="probe") as probe:
                observed_locks[name] = probe.skipped
        return orig_convert(**kwargs)

    monkeypatch.setattr(cli_main, "run_convert_spec", _spy_convert)
    ok_res = cli.invoke(
        cli_app,
        [
            "spec",
            "convert",
            spike.id,
            "--to",
            "fix",
            "--path",
            str(ws_root),
            "--project",
            "svc",
            "--json",
        ],
    )
    assert ok_res.exit_code == 0, ok_res.output
    assert observed_locks == {"scheduler": True, "orchestrator": True, "specs": True}
    assert not (ws_root / ".forgecruise" / "state" / "workspace-daemon.lock").exists()


def test_planner_converge_phase1_and_converge_stage_enforce_branch_policies(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Phases 1c/1d/1e and direct `converge_spec` enforce `allowed_kinds` while keeping 1a merge."""
    from forgecruise.config import WorkerRole

    _create_branch(temp_repo, "release/3.0")
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_branches": [],
            "branch_policies": [
                BranchPolicyRule(branches=["release/*"], allowed_kinds=[SpecKind.FIX])
            ],
        }
    )
    save_config(temp_repo, cfg)
    runner = MockRunner()
    engine, spec_store, _, host = _make_engine(temp_repo, runtime_store, cfg=cfg, runner=runner)

    disallowed = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="disallowed-converge",
        title="Feature targeting fix-only release branch",
        target_branch="release/3.0",
        spec_review=False,
        allowed_paths=["app/"],
    )
    disallowed = spec_store.save_spec(disallowed.model_copy(update={"status": SpecStatus.READY}))
    head_sha = _git(temp_repo, "rev-parse", "HEAD")
    branch_name = f"fc/{disallowed.id}-{disallowed.slug}"
    _create_branch(temp_repo, branch_name, "release/3.0")
    pr = host.ensure_pull_request(
        spec=disallowed,
        branch_name=branch_name,
        target_branch="release/3.0",
        head_sha=head_sha,
        body="test pr",
    )

    specs = spec_store.list_specs(include_archived=True)

    # Phase 1c: HandoffState.READY_FOR_CONVERGE must NOT be planned
    env_1c = HandoffEnvelope(
        project_id=cfg.project_name,
        spec_id=disallowed.id,
        spec_sha=compute_spec_sha(disallowed),
        executor_host="dispatch-host",
        stage=HandoffStage.HANDOFF,
        state=HandoffState.READY_FOR_CONVERGE,
        branch_name=branch_name,
        pr_number=pr.number,
        pr_url=pr.url,
        head_sha=head_sha,
    )
    plans_1c = engine.planner.collect_plans(
        specs=specs,
        envelopes_by_id={disallowed.id: env_1c},
        effective_role=WorkerRole.CONVERGE,
        effective_owner=None,
        normalized_spec_id=disallowed.id,
    )
    assert plans_1c == []

    # Phase 1e: WorkerRole.CONVERGE open PR discovery without fc/state must NOT be planned
    plans_1e = engine.planner.collect_plans(
        specs=specs,
        envelopes_by_id={},
        effective_role=WorkerRole.CONVERGE,
        effective_owner=None,
        normalized_spec_id=disallowed.id,
    )
    assert plans_1e == []

    # Phase 1d: Same-host HANDED_OFF run must NOT be planned
    handed_run = runtime_store.create_run(
        RunRecord(
            id=runtime_store.next_run_id(),
            spec_id=disallowed.id,
            phase=RunPhase.HANDED_OFF,
            branch_name=branch_name,
            target_branch="release/3.0",
            head_sha=head_sha,
            pr_number=pr.number,
            pr_url=pr.url,
        )
    )
    plans_1d = engine.planner.collect_plans(
        specs=specs,
        envelopes_by_id={},
        effective_role=WorkerRole.ALL,
        effective_owner=None,
        normalized_spec_id=disallowed.id,
    )
    assert plans_1d == []

    # Direct converge_spec fails closed BEFORE checkout, verification, or review
    runner.review_calls.clear()
    conv_run = engine.converge_spec(disallowed, pr=pr)
    assert conv_run.phase == RunPhase.NEEDS_HUMAN
    assert conv_run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "does not allow kind 'feat'" in conv_run.status_reason
    assert runner.review_calls == []

    # Phase 1a external merge reconciliation STILL works even if policy changed later
    runtime_store.update_run(
        handed_run.model_copy(
            update={
                "phase": RunPhase.NEEDS_HUMAN,
                "needs_human_gate": NeedsHumanGate.AWAITING_PR_APPROVAL,
            }
        )
    )
    # Use the latest run (conv_run) transitioned to AWAITING_PR_APPROVAL + merged PR
    runtime_store.update_run(
        conv_run.model_copy(
            update={
                "phase": RunPhase.NEEDS_HUMAN,
                "needs_human_gate": NeedsHumanGate.AWAITING_PR_APPROVAL,
                "pr_number": pr.number,
                "pr_url": pr.url,
                "head_sha": head_sha,
            }
        )
    )
    host.merge_pull_request(
        pr_number=pr.number, target_branch="release/3.0", commit_title="external merge"
    )
    plans_ext = engine.planner.collect_plans(
        specs=specs,
        envelopes_by_id={},
        effective_role=WorkerRole.ALL,
        effective_owner=None,
        normalized_spec_id=disallowed.id,
    )
    assert [p.action for p in plans_ext] == ["record_external_merge"]


def test_auto_merge_false_with_pending_checks_reports_approval_gate_and_cli(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Non-protected `auto_merge: false` with PENDING checks reports approval hold & pr approve."""
    _create_branch(temp_repo, "staging/pending-ci")
    _create_branch(temp_repo, "staging/req-ci")

    class _PendingChecksHost(LocalGitAdapter):
        checks = CheckStatus.PENDING

        def _with_pending(self, pr: PullRequestInfo) -> PullRequestInfo:
            return pr.model_copy(update={"checks_status": self.checks})

        def ensure_pull_request(self, **kwargs: Any) -> PullRequestInfo:
            return self._with_pending(super().ensure_pull_request(**kwargs))

        def get_pull_request(
            self, *, branch_name: str, pr_number: int | None = None
        ) -> PullRequestInfo | None:
            pr = super().get_pull_request(branch_name=branch_name, pr_number=pr_number)
            return self._with_pending(pr) if pr is not None else None

        def approve_pull_request(
            self, *, pr_number: int, approver: str = "engineer"
        ) -> PullRequestInfo:
            return self._with_pending(
                super().approve_pull_request(pr_number=pr_number, approver=approver)
            )

    # Case 1: Default require_checks_on_unprotected=False -> approval is what's blocking!
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_branches": ["main"],
            "require_checks_on_unprotected": False,
            "branch_policies": [BranchPolicyRule(branches=["staging/*"], auto_merge=False)],
        }
    )
    save_config(temp_repo, cfg)
    host = _PendingChecksHost(temp_repo, runtime_store)
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, host=host)

    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="pending-ci-hold",
        title="Manual hold with pending checks",
        target_branch="staging/pending-ci",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(s1.id, config=cfg)

    r1 = engine.tick(spec_id=s1.id)[0]
    assert r1.phase == RunPhase.NEEDS_HUMAN
    assert r1.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert "awaiting human pr approval" in r1.status_reason.lower()
    assert "waiting for ci checks" not in r1.status_reason.lower()
    assert r1.suggested_cli == f"forgecruise pr approve {s1.id}"

    # Approving releases the hold cleanly even while checks remain PENDING
    landed = engine.approve_pr(s1.id, approver="alice")
    assert landed.phase == RunPhase.MERGED

    # Case 2: require_checks_on_unprotected=True with PENDING checks -> truly waiting for CI
    cfg_req = cfg.model_copy(update={"require_checks_on_unprotected": True})
    save_config(temp_repo, cfg_req)
    engine_req, _, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg_req, host=host)

    s2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="req-ci-pending",
        title="Manual hold with required pending checks",
        target_branch="staging/req-ci",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(s2.id, config=cfg_req)

    r2 = engine_req.tick(spec_id=s2.id)[0]
    assert r2.phase == RunPhase.NEEDS_HUMAN
    assert r2.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert "waiting for ci checks" in r2.status_reason.lower()
    assert f"forgecruise pr approve {s2.id}" in r2.status_reason
    assert r2.suggested_cli == f"forgecruise run once --spec {s2.id}"

    host.checks = CheckStatus.PASSED
    engine_req.tick(spec_id=s2.id)
    refreshed = runtime_store.get_run(r2.id)
    assert refreshed.phase == RunPhase.NEEDS_HUMAN
    assert refreshed.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert "awaiting human PR approval" in refreshed.status_reason
    assert "pending" not in refreshed.status_reason
    assert refreshed.suggested_cli == f"forgecruise pr approve {s2.id}"
    assert engine_req.approve_pr(s2.id, approver="alice").phase == RunPhase.MERGED
