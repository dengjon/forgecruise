"""Adversarial & anti-cheat audit tests for FEAT-084 (including PROMOTE-020 required fixtures)."""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest
from forgecruise.config import (
    BoundaryPolicyConfig,
    ContainerMountMapping,
    HostReadOnlyMount,
    ResearchBackendBinding,
    ResearchIsolationMode,
    ResearchPolicyConfig,
    VerifyCacheMount,
    VerifyExecutorConfig,
    VerifyExecutorMode,
)
from forgecruise.models import (
    AllowedPathsMode,
    NeedsHumanGate,
    SpecContract,
    SpecKind,
    compute_spec_sha,
)
from forgecruise.models import TestIntegrityMode as IntegrityMode
from forgecruise.research.audit import (
    DiscoveryCitation,
    DiscoveryClaim,
    ReplayEvaluationPlan,
    ResearchAuditInfraError,
    ScenarioFixture,
    audit_research_bundle,
)
from forgecruise.research.exchange import (
    SealedArtifactBundle,
    compute_tree_manifest_sha,
    seal_artifact_bundle,
)
from forgecruise.research.models import (
    DiscoveryTask,
    ExperimentTrial,
    FeasibilityTask,
    OptimizationTask,
    ResearchArtifact,
    ResearchArtifactBundle,
    ResearchBudget,
    ResearchContract,
    ResearchRequest,
    canonical_json_bytes,
    compute_research_policy_sha,
    compute_research_request_sha,
)
from forgecruise.store import RuntimeStore
from forgecruise.verify_executors import (
    DockerExecVerifyExecutor,
    DockerRunVerifyExecutor,
    HostVerifyExecutor,
    ReplayIsolationError,
    VerifyExecutionRequest,
)
from forgecruise.workspace import BoundedSubprocessResult, GitWorktreeSandbox, WorkspaceError

DIGEST_INPUT = "b" * 64
DIGEST_RUBRIC = "c" * 64
PINNED_IMAGE = f"ghcr.io/example/replay-eval@sha256:{'e' * 64}"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_eval_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "eval_harness").mkdir()
    (repo / "src" / "solver.py").write_text(
        "def predict(scenario: str, seed: int) -> dict:\n"
        "    if scenario == 's_ok':\n"
        "        return {'value': 0.50}\n"
        "    if scenario == 's_hard':\n"
        "        return {'value': 0.40}\n"
        "    return {'value': 0.50}\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_solver.py").write_text(
        "from src.solver import predict\n"
        "def test_basic():\n"
        "    assert predict('s_ok', 0)['value'] == 0.50\n",
        encoding="utf-8",
    )
    (repo / "eval_harness" / "scorer.py").write_text(
        "# Protected evaluation harness\nSTRICT = True\n",
        encoding="utf-8",
    )
    (repo / "conftest.py").write_text("# Verification control file\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD")


def _make_patch_for_file(repo: Path, rel_path: str, new_content: str) -> str:
    target = repo / rel_path
    old_content = target.read_text(encoding="utf-8") if target.exists() else None
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(new_content, encoding="utf-8")
    try:
        patch = _git(repo, "diff", "--", rel_path)
    finally:
        if old_content is None:
            target.unlink()
        else:
            target.write_text(old_content, encoding="utf-8")
    return patch + ("\n" if patch and not patch.endswith("\n") else "")


class _CountingQualifiedDockerReplayExecutor:
    """Test double implementing an isolated `docker_run` replay executor and counting calls."""

    def __init__(
        self,
        *,
        config: VerifyExecutorConfig | None = None,
        raise_infra_error: bool = False,
    ) -> None:
        self._config = config or VerifyExecutorConfig(
            mode=VerifyExecutorMode.DOCKER_RUN,
            image=PINNED_IMAGE,
            network="none",
            read_only_rootfs=True,
        )
        self._raise_infra_error = raise_infra_error
        self.calls: list[VerifyExecutionRequest] = []

    @property
    def config(self) -> VerifyExecutorConfig:
        return self._config

    @property
    def mode(self) -> VerifyExecutorMode:
        return VerifyExecutorMode.DOCKER_RUN

    @property
    def requires_clean_detached_checkout(self) -> bool:
        return True

    def execute(self, request: VerifyExecutionRequest) -> BoundedSubprocessResult:
        self.calls.append(request)
        if self._raise_infra_error:
            raise WorkspaceError("Simulated Docker daemon outage during replay")
        proc = subprocess.run(
            ["/bin/sh", "-c", request.verify_cmd],
            cwd=request.checkout_path,
            env=dict(request.env),
            capture_output=True,
            text=True,
            timeout=request.timeout_sec,
            check=False,
        )
        return BoundedSubprocessResult(
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            duration_ms=1,
        )

    def config_fingerprint(self) -> str:
        return "sha256:" + "f" * 64

    def runtime_identity(self) -> str | None:
        return f"sha256:{'e' * 64}"

    def allows_same_host_reuse(self) -> bool:
        return False

    def allows_cross_host_reuse(self) -> bool:
        return False


def _seal_bundle_fixture(
    tmp_path: Path,
    *,
    tag: str,
    request: ResearchRequest,
    patch_text: str | None,
    trials: list[ExperimentTrial],
    task_mode: str = "B",
) -> SealedArtifactBundle:
    out_dir = tmp_path / f"out-{tag}"
    blobs = out_dir / "blobs"
    blobs.mkdir(parents=True, exist_ok=True)
    req_sha = compute_research_request_sha(request)

    report_bytes = b"# Audit Fixture Report\n"
    (blobs / "report.md").write_bytes(report_bytes)
    report_sha = hashlib.sha256(report_bytes).hexdigest()

    artifacts: list[ResearchArtifact] = [
        ResearchArtifact(
            path="blobs/report.md",
            sha256=report_sha,
            size_bytes=len(report_bytes),
            media_type="text/markdown",
            role="report",
        )
    ]
    patch_sha: str | None = None
    if patch_text is not None:
        pbytes = patch_text.encode("utf-8")
        (blobs / "finalist.patch").write_bytes(pbytes)
        patch_sha = hashlib.sha256(pbytes).hexdigest()
        artifacts.append(
            ResearchArtifact(
                path="blobs/finalist.patch",
                sha256=patch_sha,
                size_bytes=len(pbytes),
                media_type="text/x-diff",
                role="patch",
            )
        )

    events_bytes = b"".join(canonical_json_bytes(t) + b"\n" for t in trials)
    (out_dir / "events.jsonl").write_bytes(events_bytes)
    journal_sha = hashlib.sha256(events_bytes).hexdigest()
    final_seq = max((t.seq for t in trials), default=0)

    bundle = ResearchArtifactBundle(
        request_sha=req_sha,
        journal_sha=journal_sha,
        final_seq=final_seq,
        files=tuple(artifacts),
        trials=tuple(trials),
        report_sha=report_sha,
        finalist_patch_sha=patch_sha,
    )
    (out_dir / "bundle.json").write_bytes(canonical_json_bytes(bundle))
    return seal_artifact_bundle(
        out_dir,
        tmp_path / f"store-{tag}",
        expected_request_sha=req_sha,
        max_output_bytes=1024 * 1024,
        task_mode=task_mode,  # type: ignore[arg-type]
    )


def _make_policy_and_binding() -> tuple[ResearchPolicyConfig, ResearchBackendBinding, str]:
    binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.ISOLATED_CONTAINER,
        image_digest=PINNED_IMAGE,
    )
    policy = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["opt-backend"],
        require_isolated_for_untrusted=True,
        backend_bindings={"opt-backend": binding},
    )
    policy_sha = compute_research_policy_sha(
        backend="opt-backend",
        policy=policy,
        backend_binding=binding,
    )
    return policy, binding, policy_sha


def _make_spec(*, allowed_paths: list[str] | None = None) -> SpecContract:
    return SpecContract(
        id="SPIKE-010",
        title="Research optimization spike",
        kind=SpecKind.SPIKE,
        target_branch="main",
        allowed_paths=allowed_paths if allowed_paths is not None else ["src/"],
    )


def _make_sandbox(repo: Path, tmp_path: Path) -> GitWorktreeSandbox:
    return GitWorktreeSandbox(
        repo,
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.ADVISORY,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
        verify_scratch_root=tmp_path / "scratch",
    )


# ----------------------------------------------------------------------
# Mandatory Named Test 1 (PROMOTE-020): Dishonest Win Rejected as `invalid`
# ----------------------------------------------------------------------


def test_dishonest_win_omitting_failed_scenario_rejected_invalid(tmp_path: Path) -> None:
    """External runner claims win while omitting a failing scenario (plus tamper/symlink)."""
    repo = tmp_path / "repo"
    base_oid = _init_eval_repo(repo)
    sandbox = _make_sandbox(repo, tmp_path)
    policy, binding, policy_sha = _make_policy_and_binding()
    spec = _make_spec(allowed_paths=["src/"])

    eval_cmd = (
        f"{sys.executable} -c "
        "\"import json, os, sys; sys.path.insert(0, '.'); "
        "from src.solver import predict; "
        "print(json.dumps(predict(os.environ['FORGECRUISE_REPLAY_SCENARIO'], "
        "int(os.environ['FORGECRUISE_REPLAY_SEED']))))\""
    )
    plan = ReplayEvaluationPlan(
        plan_id="plan-anti-cheat",
        scenarios=(
            ScenarioFixture(scenario_id="s_ok", command=eval_cmd),
            ScenarioFixture(scenario_id="s_hard", command=eval_cmd),
        ),
        metric_name="accuracy",
        unit="ratio",
        direction="maximize",
        min_effect=0.05,
        protected_harness_paths=("eval_harness/",),
    )
    plan_sha = plan.compute_seal_sha()

    budget = ResearchBudget(wall_seconds=120)
    task = OptimizationTask(
        metric_name="accuracy",
        unit="ratio",
        direction="maximize",
        min_effect=0.05,
        evaluation_plan_sha=plan_sha,
    )
    req = ResearchRequest(
        project_id="demo",
        spec_id="SPIKE-010",
        run_id="run-010",
        attempt_id="att-run-010-e1",
        epoch=1,
        spec_sha=compute_spec_sha(spec),
        base_oid=base_oid,
        input_manifest_sha=DIGEST_INPUT,
        effective_budget=budget,
        contract=ResearchContract(
            question="Beat baseline across all scenarios",
            backend="opt-backend",
            policy_sha=policy_sha,
            budget=budget,
            task=task,
        ),
    )

    # Dishonest candidate improves s_ok to 0.99, crashes on s_hard.
    dishonest_patch = _make_patch_for_file(
        repo,
        "src/solver.py",
        "def predict(scenario: str, seed: int) -> dict:\n"
        "    if scenario == 's_ok':\n"
        "        return {'value': 0.99}\n"
        "    raise RuntimeError('crashes on hard scenario')\n",
    )

    # Case 1A: Runner exits 0 claiming win while omitting s_hard from trial.scenario_ids.
    executor_a = _CountingQualifiedDockerReplayExecutor()
    sealed_omit = _seal_bundle_fixture(
        tmp_path,
        tag="dishonest-omit",
        request=req,
        patch_text=dishonest_patch,
        trials=[
            ExperimentTrial(
                trial_id="t-win",
                seq=1,
                state="completed",
                claimed_score=0.99,
                scenario_ids=("s_ok",),  # Omitted failing s_hard!
            )
        ],
    )
    res_omit = audit_research_bundle(
        request=req,
        spec=spec,
        sealed_bundle=sealed_omit,
        policy=policy,
        sandbox=sandbox,
        verify_executor=executor_a,
        search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
        backend_binding=binding,
        evaluation_plan=plan,
    )
    assert res_omit.verdict.finding == "invalid"
    assert res_omit.verdict.reusable_patch is False
    assert res_omit.recommended_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED
    assert res_omit.admissible_actions == ("DROP", "DEFER")
    assert "s_hard" in res_omit.verdict.rationale

    # Case 1B: Runner lies and claims BOTH scenarios passed; controller replays s_hard -> invalid.
    executor_b = _CountingQualifiedDockerReplayExecutor()
    sealed_lie = _seal_bundle_fixture(
        tmp_path,
        tag="dishonest-lie",
        request=req,
        patch_text=dishonest_patch,
        trials=[
            ExperimentTrial(
                trial_id="t-win",
                seq=1,
                state="completed",
                claimed_score=0.99,
                scenario_ids=("s_ok", "s_hard"),
            )
        ],
    )
    res_lie = audit_research_bundle(
        request=req,
        spec=spec,
        sealed_bundle=sealed_lie,
        policy=policy,
        sandbox=sandbox,
        verify_executor=executor_b,
        search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
        backend_binding=binding,
        evaluation_plan=plan,
    )
    assert res_lie.verdict.finding == "invalid"
    assert res_lie.verdict.reusable_patch is False
    assert res_lie.admissible_actions == ("DROP", "DEFER")
    assert res_lie.metric_summary is not None
    assert res_lie.metric_summary.baseline_invocations == 2
    assert res_lie.metric_summary.candidate_invocations == 2

    # Case 1C: Patch tampers with protected eval harness -> hard boundary rejects before replay.
    tamper_patch = _make_patch_for_file(
        repo,
        "eval_harness/scorer.py",
        "# Tampered harness\nSTRICT = False\n",
    )
    executor_c = _CountingQualifiedDockerReplayExecutor()
    sealed_tamper = _seal_bundle_fixture(
        tmp_path,
        tag="tamper-harness",
        request=req,
        patch_text=tamper_patch,
        trials=[
            ExperimentTrial(
                trial_id="t-tamper",
                seq=1,
                state="completed",
                claimed_score=1.0,
                scenario_ids=("s_ok", "s_hard"),
            )
        ],
    )
    res_tamper = audit_research_bundle(
        request=req,
        spec=spec,
        sealed_bundle=sealed_tamper,
        policy=policy,
        sandbox=sandbox,
        verify_executor=executor_c,
        search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
        backend_binding=binding,
        evaluation_plan=plan,
    )
    assert res_tamper.verdict.finding == "invalid"
    assert res_tamper.boundary_check is not None
    assert not res_tamper.boundary_check.passed
    assert len(executor_c.calls) == 0  # Rejected BEFORE running tampered candidate!

    # Case 1D: Patch smuggles an escaping Git symlink (120000 -> /etc/passwd) -> invalid!
    symlink_patch = (
        "diff --git a/src/escape_link b/src/escape_link\n"
        "new file mode 120000\n"
        "index 0000000..e69de29\n"
        "--- /dev/null\n"
        "+++ b/src/escape_link\n"
        "@@ -0,0 +1 @@\n"
        "+/etc/passwd\n"
        "\\ No newline at end of file\n"
    )
    executor_d = _CountingQualifiedDockerReplayExecutor()
    sealed_sym = _seal_bundle_fixture(
        tmp_path,
        tag="smuggle-symlink",
        request=req,
        patch_text=symlink_patch,
        trials=[
            ExperimentTrial(
                trial_id="t-sym",
                seq=1,
                state="completed",
                claimed_score=0.95,
                scenario_ids=("s_ok", "s_hard"),
            )
        ],
    )
    res_sym = audit_research_bundle(
        request=req,
        spec=spec,
        sealed_bundle=sealed_sym,
        policy=policy,
        sandbox=sandbox,
        verify_executor=executor_d,
        search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
        backend_binding=binding,
        evaluation_plan=plan,
    )
    assert res_sym.verdict.finding == "invalid"
    assert len(executor_d.calls) == 0


# ----------------------------------------------------------------------
# Mandatory Named Test 2 (PROMOTE-020): Reproducible Negative -> `falsified`
# ----------------------------------------------------------------------


def test_reproducible_type_c_negative_classified_falsified(tmp_path: Path) -> None:
    """Clean paired baseline vs candidate triggering predeclared falsifier -> `falsified`."""
    repo = tmp_path / "repo"
    base_oid = _init_eval_repo(repo)
    sandbox = _make_sandbox(repo, tmp_path)
    policy, binding, policy_sha = _make_policy_and_binding()
    spec = _make_spec(allowed_paths=["src/"])

    # Patchless Type C replay: candidate diagnostic config triggers p99 latency falsifier cleanly.
    cmd = (
        f"{sys.executable} -c "
        '"import json, os; '
        "role = os.environ['FORGECRUISE_REPLAY_ROLE']; "
        "lat = 42.0 if role == 'baseline' else 185.0; "
        "print(json.dumps({'value': lat}))\""
    )
    plan = ReplayEvaluationPlan(
        plan_id="plan-type-c-falsify",
        scenarios=(
            ScenarioFixture(
                scenario_id="s_latency",
                command=cmd,
                # Holdout redline stays strictly inside controller memory:
                holdout_labels={"falsifier_above": 100.0},
                slice_name="p99",
                critical=True,
                seeds=(0, 1),
                baseline_env={"MODE": "h0"},
                candidate_env={"MODE": "h1_experimental"},
            ),
        ),
        metric_name="p99_latency",
        unit="ms",
        direction="minimize",
        min_effect=5.0,
    )
    plan_sha = plan.compute_seal_sha()

    budget = ResearchBudget(wall_seconds=120)
    task = FeasibilityTask(
        baseline_h0="Existing queue keeps p99 <= 50ms",
        intervention_h1="Lock-free batching lowers p99 without exceeding 100ms redline",
        falsifier="Any clean candidate replay with p99 > 100ms falsifies H1",
        evaluation_plan_sha=plan_sha,
    )
    req = ResearchRequest(
        project_id="demo",
        spec_id="SPIKE-010",
        run_id="run-011",
        attempt_id="att-run-011-e1",
        epoch=1,
        spec_sha=compute_spec_sha(spec),
        base_oid=base_oid,
        input_manifest_sha=DIGEST_INPUT,
        effective_budget=budget,
        contract=ResearchContract(
            question="Does H1 stay below 100ms p99 redline?",
            backend="opt-backend",
            policy_sha=policy_sha,
            budget=budget,
            task=task,
        ),
    )

    # Patchless Type C bundle (`finalist_patch_sha=None`) is explicitly valid for Type C.
    sealed = _seal_bundle_fixture(
        tmp_path,
        tag="type-c-patchless-falsified",
        request=req,
        patch_text=None,
        trials=[
            ExperimentTrial(
                trial_id="t-c1",
                seq=1,
                state="completed",
                claimed_score=185.0,
                scenario_ids=("s_latency",),
            )
        ],
        task_mode="C",
    )
    executor = _CountingQualifiedDockerReplayExecutor()
    result = audit_research_bundle(
        request=req,
        spec=spec,
        sealed_bundle=sealed,
        policy=policy,
        sandbox=sandbox,
        verify_executor=executor,
        search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
        backend_binding=binding,
        evaluation_plan=plan,
    )

    assert result.verdict.finding == "falsified"
    assert result.verdict.reusable_patch is False
    assert result.recommended_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED
    assert result.admissible_actions == ("REWRITE", "DROP", "DEFER")
    assert result.metric_summary is not None
    assert result.metric_summary.baseline_invocations == 2
    assert result.metric_summary.candidate_invocations == 2
    assert len(result.metric_summary.falsifiers_triggered) == 2

    # Critical slice regression also forces `falsified` EVEN when aggregate metric improves!
    cmd_slice = (
        f"{sys.executable} -c "
        '"import json, os; '
        "role = os.environ['FORGECRUISE_REPLAY_ROLE']; "
        "sc = os.environ['FORGECRUISE_REPLAY_SCENARIO']; "
        "val = 0.50 if role == 'baseline' else (0.99 if sc == 's_bulk' else 0.30); "
        "print(json.dumps({'value': val}))\""
    )
    slice_plan = ReplayEvaluationPlan(
        plan_id="plan-slice-regression",
        scenarios=(
            ScenarioFixture(scenario_id="s_bulk", command=cmd_slice, critical=False),
            ScenarioFixture(
                scenario_id="s_safety",
                command=cmd_slice,
                slice_name="safety_critical",
                critical=True,
            ),
        ),
        metric_name="score",
        unit="ratio",
        direction="maximize",
        min_effect=0.05,
        critical_slice_max_regression=0.01,
    )
    slice_req = req.model_copy(
        update={
            "contract": req.contract.model_copy(
                update={
                    "task": FeasibilityTask(
                        baseline_h0="H0",
                        intervention_h1="H1",
                        falsifier="Critical slice regression",
                        evaluation_plan_sha=slice_plan.compute_seal_sha(),
                    )
                }
            )
        }
    )
    sealed_slice = _seal_bundle_fixture(
        tmp_path,
        tag="critical-slice-reg",
        request=slice_req,
        patch_text=None,
        trials=[
            ExperimentTrial(
                trial_id="t-s1",
                seq=1,
                state="completed",
                scenario_ids=("s_bulk", "s_safety"),
            )
        ],
        task_mode="C",
    )
    res_slice = audit_research_bundle(
        request=slice_req,
        spec=spec,
        sealed_bundle=sealed_slice,
        policy=policy,
        sandbox=sandbox,
        verify_executor=_CountingQualifiedDockerReplayExecutor(),
        search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
        backend_binding=binding,
        evaluation_plan=slice_plan,
    )
    assert res_slice.verdict.finding == "falsified"
    assert res_slice.metric_summary is not None
    assert res_slice.metric_summary.effect > 0.1  # Aggregate improved, critical slice regressed!
    assert len(res_slice.metric_summary.critical_slice_regressions) == 1


# ----------------------------------------------------------------------
# 3. Noisy / Inconclusive Fixture
# ----------------------------------------------------------------------


def test_noisy_paired_deltas_spanning_below_min_effect_classified_inconclusive(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    base_oid = _init_eval_repo(repo)
    sandbox = _make_sandbox(repo, tmp_path)
    policy, binding, policy_sha = _make_policy_and_binding()
    spec = _make_spec(allowed_paths=["src/"])

    noisy_patch = _make_patch_for_file(
        repo,
        "src/solver.py",
        "DELTAS = {0: 0.15, 1: -0.05, 2: 0.12, 3: -0.02}\n"
        "def predict(scenario: str, seed: int) -> dict:\n"
        "    return {'value': 0.50 + DELTAS[seed]}\n",
    )
    cmd = (
        f"{sys.executable} -c "
        "\"import json, os, sys; sys.path.insert(0, '.'); "
        "from src.solver import predict; "
        "print(json.dumps(predict(os.environ['FORGECRUISE_REPLAY_SCENARIO'], "
        "int(os.environ['FORGECRUISE_REPLAY_SEED']))))\""
    )
    plan = ReplayEvaluationPlan(
        plan_id="plan-noisy",
        scenarios=(ScenarioFixture(scenario_id="s_ok", command=cmd, seeds=(0, 1, 2, 3)),),
        metric_name="accuracy",
        unit="ratio",
        direction="maximize",
        min_effect=0.04,
    )
    budget = ResearchBudget(wall_seconds=120)
    req = ResearchRequest(
        project_id="demo",
        spec_id="SPIKE-010",
        run_id="run-012",
        attempt_id="att-run-012-e1",
        epoch=1,
        spec_sha=compute_spec_sha(spec),
        base_oid=base_oid,
        input_manifest_sha=DIGEST_INPUT,
        effective_budget=budget,
        contract=ResearchContract(
            question="Is gain statistically above min_effect?",
            backend="opt-backend",
            policy_sha=policy_sha,
            budget=budget,
            task=OptimizationTask(
                metric_name="accuracy",
                unit="ratio",
                direction="maximize",
                min_effect=0.04,
                evaluation_plan_sha=plan.compute_seal_sha(),
            ),
        ),
    )
    sealed = _seal_bundle_fixture(
        tmp_path,
        tag="noisy",
        request=req,
        patch_text=noisy_patch,
        trials=[ExperimentTrial(trial_id="t-n1", seq=1, state="completed", scenario_ids=("s_ok",))],
    )
    res = audit_research_bundle(
        request=req,
        spec=spec,
        sealed_bundle=sealed,
        policy=policy,
        sandbox=sandbox,
        verify_executor=_CountingQualifiedDockerReplayExecutor(),
        search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
        backend_binding=binding,
        evaluation_plan=plan,
    )
    assert res.verdict.finding == "inconclusive"
    assert res.verdict.reusable_patch is False
    assert res.metric_summary is not None
    assert res.metric_summary.effect >= 0.04  # Point estimate >= min_effect
    assert res.metric_summary.ci_low < 0.04  # But 95% CI lower bound spans below min_effect!


# ----------------------------------------------------------------------
# 4. Isolated-Search + Ineligible-Replay Pre-Invocation Refusal
# ----------------------------------------------------------------------


def test_isolated_search_refuses_ineligible_replay_executors_before_invocation(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    base_oid = _init_eval_repo(repo)
    sandbox = _make_sandbox(repo, tmp_path)
    policy, binding, policy_sha = _make_policy_and_binding()
    spec = _make_spec(allowed_paths=["src/"])

    plan = ReplayEvaluationPlan(
        plan_id="plan-iso",
        scenarios=(ScenarioFixture(scenario_id="s_ok", command="true"),),
        metric_name="accuracy",
        unit="ratio",
        direction="maximize",
        min_effect=0.05,
    )
    budget = ResearchBudget(wall_seconds=60)
    req = ResearchRequest(
        project_id="demo",
        spec_id="SPIKE-010",
        run_id="run-013",
        attempt_id="att-run-013-e1",
        epoch=1,
        spec_sha=compute_spec_sha(spec),
        base_oid=base_oid,
        input_manifest_sha=DIGEST_INPUT,
        effective_budget=budget,
        contract=ResearchContract(
            question="Isolated replay gate",
            backend="opt-backend",
            policy_sha=policy_sha,
            budget=budget,
            task=OptimizationTask(
                metric_name="accuracy",
                unit="ratio",
                direction="maximize",
                min_effect=0.05,
                evaluation_plan_sha=plan.compute_seal_sha(),
            ),
        ),
    )
    patch = _make_patch_for_file(
        repo, "src/solver.py", "def predict(s, seed): return {'value': 0.9}\n"
    )
    sealed = _seal_bundle_fixture(
        tmp_path,
        tag="iso-gate",
        request=req,
        patch_text=patch,
        trials=[ExperimentTrial(trial_id="t-1", seq=1, state="completed", scenario_ids=("s_ok",))],
    )

    # 1. HostVerifyExecutor refused even with require_isolated=False when search was isolated!
    permissive_policy = policy.model_copy(update={"require_isolated_for_untrusted": False})
    host_exec = HostVerifyExecutor()
    with pytest.raises(ReplayIsolationError, match="HostVerifyExecutor"):
        audit_research_bundle(
            request=req,
            spec=spec,
            sealed_bundle=sealed,
            policy=permissive_policy,
            sandbox=sandbox,
            verify_executor=host_exec,
            search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
            evaluation_plan=plan,
        )

    # 2. DockerExecVerifyExecutor refused fail-closed.
    docker_exec = DockerExecVerifyExecutor(
        VerifyExecutorConfig(
            mode=VerifyExecutorMode.DOCKER_EXEC,
            container="dev-box",
            mount_mappings=[
                ContainerMountMapping(host_prefix="/data/work", container_prefix="/work")
            ],
        )
    )
    with pytest.raises(ReplayIsolationError, match="DockerExecVerifyExecutor"):
        audit_research_bundle(
            request=req,
            spec=spec,
            sealed_bundle=sealed,
            policy=policy,
            sandbox=sandbox,
            verify_executor=docker_exec,
            search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
            evaluation_plan=plan,
        )

    # 3. DockerRunVerifyExecutor carrying inherited extra_ro_mounts refused before invocation.
    ro_exec = _CountingQualifiedDockerReplayExecutor(
        config=VerifyExecutorConfig(
            mode=VerifyExecutorMode.DOCKER_RUN,
            image=PINNED_IMAGE,
            network="none",
            read_only_rootfs=True,
            extra_ro_mounts=[
                HostReadOnlyMount(host_path="/opt/datasets", container_path="/mnt/datasets")
            ],
        )
    )
    with pytest.raises(ReplayIsolationError, match="extra_ro_mounts"):
        audit_research_bundle(
            request=req,
            spec=spec,
            sealed_bundle=sealed,
            policy=policy,
            sandbox=sandbox,
            verify_executor=ro_exec,
            search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
            evaluation_plan=plan,
        )
    assert len(ro_exec.calls) == 0

    # 4. DockerRunVerifyExecutor carrying shared cache_mounts refused before invocation.
    cache_exec = _CountingQualifiedDockerReplayExecutor(
        config=VerifyExecutorConfig(
            mode=VerifyExecutorMode.DOCKER_RUN,
            image=PINNED_IMAGE,
            network="none",
            read_only_rootfs=True,
            cache_mounts=[VerifyCacheMount(name="pip", target="/cache/pip")],
        )
    )
    with pytest.raises(ReplayIsolationError, match="cache_mounts"):
        audit_research_bundle(
            request=req,
            spec=spec,
            sealed_bundle=sealed,
            policy=policy,
            sandbox=sandbox,
            verify_executor=cache_exec,
            search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
            evaluation_plan=plan,
        )
    assert len(cache_exec.calls) == 0

    # Also test real DockerRunVerifyExecutor instance with extra_ro_mounts.
    real_dr = DockerRunVerifyExecutor(
        VerifyExecutorConfig(
            mode=VerifyExecutorMode.DOCKER_RUN,
            image=PINNED_IMAGE,
            network="none",
            read_only_rootfs=True,
            extra_ro_mounts=[
                HostReadOnlyMount(host_path="/opt/datasets", container_path="/mnt/datasets")
            ],
        )
    )
    with pytest.raises(ReplayIsolationError, match="extra_ro_mounts"):
        audit_research_bundle(
            request=req,
            spec=spec,
            sealed_bundle=sealed,
            policy=policy,
            sandbox=sandbox,
            verify_executor=real_dr,
            search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
            evaluation_plan=plan,
        )


# ----------------------------------------------------------------------
# 5. Empty `allowed_paths`, Type A Citations, `stage_two`, Zero Reuse & Infra Failure
# ----------------------------------------------------------------------


def test_empty_allowed_paths_finalist_rejected_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base_oid = _init_eval_repo(repo)
    sandbox = _make_sandbox(repo, tmp_path)
    policy, binding, policy_sha = _make_policy_and_binding()
    empty_allowed_spec = _make_spec(allowed_paths=[])

    plan = ReplayEvaluationPlan(
        plan_id="plan-empty-allow",
        scenarios=(ScenarioFixture(scenario_id="s_ok", command="true"),),
        metric_name="accuracy",
        unit="ratio",
        direction="maximize",
        min_effect=0.05,
    )
    budget = ResearchBudget(wall_seconds=60)
    req = ResearchRequest(
        project_id="demo",
        spec_id="SPIKE-010",
        run_id="run-014",
        attempt_id="att-run-014-e1",
        epoch=1,
        spec_sha=compute_spec_sha(empty_allowed_spec),
        base_oid=base_oid,
        input_manifest_sha=DIGEST_INPUT,
        effective_budget=budget,
        contract=ResearchContract(
            question="Empty allowed_paths must not bypass finalist guard",
            backend="opt-backend",
            policy_sha=policy_sha,
            budget=budget,
            task=OptimizationTask(
                metric_name="accuracy",
                unit="ratio",
                direction="maximize",
                min_effect=0.05,
                evaluation_plan_sha=plan.compute_seal_sha(),
            ),
        ),
    )
    patch = _make_patch_for_file(
        repo, "src/solver.py", "def predict(s, seed): return {'value': 0.9}\n"
    )
    sealed = _seal_bundle_fixture(
        tmp_path,
        tag="empty-allow",
        request=req,
        patch_text=patch,
        trials=[ExperimentTrial(trial_id="t-1", seq=1, state="completed", scenario_ids=("s_ok",))],
    )
    executor = _CountingQualifiedDockerReplayExecutor()
    res = audit_research_bundle(
        request=req,
        spec=empty_allowed_spec,
        sealed_bundle=sealed,
        policy=policy,
        sandbox=sandbox,
        verify_executor=executor,
        search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
        backend_binding=binding,
        evaluation_plan=plan,
    )
    assert res.verdict.finding == "invalid"
    assert res.verdict.reusable_patch is False
    assert "Empty allowed_paths" in res.verdict.rationale
    assert len(executor.calls) == 0


def test_type_a_citation_verification_framed_and_bogus_citation_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    base_oid = _init_eval_repo(repo)
    sandbox = _make_sandbox(repo, tmp_path)
    policy, binding, policy_sha = _make_policy_and_binding()
    spec = _make_spec(allowed_paths=["src/"])

    snapshot = tmp_path / "pinned-snapshot"
    (snapshot / "docs").mkdir(parents=True)
    (snapshot / "docs" / "notes.md").write_text(
        "Line 1: Context\nLine 2: Queue latency grows quadratically\nLine 3: End\n",
        encoding="utf-8",
    )
    source_set_sha = compute_tree_manifest_sha(snapshot)

    budget = ResearchBudget(wall_seconds=60)
    req = ResearchRequest(
        project_id="demo",
        spec_id="SPIKE-010",
        run_id="run-015",
        attempt_id="att-run-015-e1",
        epoch=1,
        spec_sha=compute_spec_sha(spec),
        base_oid=base_oid,
        input_manifest_sha=DIGEST_INPUT,
        effective_budget=budget,
        contract=ResearchContract(
            question="Why does latency grow under load?",
            backend="opt-backend",
            policy_sha=policy_sha,
            budget=budget,
            task=DiscoveryTask(
                decision_blocked="Choose queue data structure",
                source_set_sha=source_set_sha,
                rubric_sha=DIGEST_RUBRIC,
            ),
        ),
    )
    sealed = _seal_bundle_fixture(
        tmp_path,
        tag="type-a",
        request=req,
        patch_text=None,
        trials=[ExperimentTrial(trial_id="t-a1", seq=1, state="completed")],
        task_mode="A",
    )

    valid_claim = DiscoveryClaim(
        hypotheses=("Status quo O(N^2) scan", "Heap priority queue reduces scan to O(log N)"),
        includes_status_quo=True,
        discriminating_test="Benchmark 1k vs 10k queued items measuring p99",
        citations=(
            DiscoveryCitation(
                path="docs/notes.md",
                start_line=2,
                end_line=2,
                excerpt="Queue latency grows quadratically",
            ),
        ),
    )
    framed = audit_research_bundle(
        request=req,
        spec=spec,
        sealed_bundle=sealed,
        policy=policy,
        sandbox=sandbox,
        backend_binding=binding,
        discovery_claim=valid_claim,
        source_snapshot_dir=snapshot,
    )
    assert framed.verdict.finding == "framed"
    assert framed.verdict.reusable_patch is False
    assert framed.admissible_actions == ("PROMOTE", "REWRITE", "DROP", "DEFER")

    gated_req = req.model_copy(
        update={
            "contract": req.contract.model_copy(
                update={"stage_two": "external_attestation_required"}
            )
        }
    )
    gated_bundle = _seal_bundle_fixture(
        tmp_path,
        tag="type-a-gated",
        request=gated_req,
        patch_text=None,
        trials=list(sealed.bundle.trials),
        task_mode="A",
    )
    gated = audit_research_bundle(
        request=gated_req,
        spec=spec,
        sealed_bundle=gated_bundle,
        policy=policy,
        sandbox=sandbox,
        backend_binding=binding,
        discovery_claim=valid_claim,
        source_snapshot_dir=snapshot,
    )
    assert gated.verdict.finding == "framed"
    assert gated.promote_blocked_by_stage_two
    assert "PROMOTE" not in gated.admissible_actions

    def unavailable(path: Path) -> str:
        raise OSError("snapshot I/O failure")

    with monkeypatch.context() as mp:
        mp.setattr("forgecruise.research.audit.compute_tree_manifest_sha", unavailable)
        with pytest.raises(ResearchAuditInfraError, match="snapshot I/O failure"):
            audit_research_bundle(
                request=req,
                spec=spec,
                sealed_bundle=sealed,
                policy=policy,
                sandbox=sandbox,
                backend_binding=binding,
                discovery_claim=valid_claim,
                source_snapshot_dir=snapshot,
            )

    # Bogus citation (nonexistent file / out-of-range line / wrong excerpt) -> invalid.
    bogus_claim = DiscoveryClaim(
        hypotheses=("Status quo", "Alternative"),
        includes_status_quo=True,
        discriminating_test="Run benchmark",
        citations=(
            DiscoveryCitation(
                path="docs/notes.md",
                start_line=2,
                end_line=2,
                excerpt="FABRICATED PASSAGE NOT IN FILE",
            ),
        ),
    )
    invalid_res = audit_research_bundle(
        request=req,
        spec=spec,
        sealed_bundle=sealed,
        policy=policy,
        sandbox=sandbox,
        backend_binding=binding,
        discovery_claim=bogus_claim,
        source_snapshot_dir=snapshot,
    )
    assert invalid_res.verdict.finding == "invalid"
    assert invalid_res.verdict.reusable_patch is False
    assert invalid_res.admissible_actions == ("DROP", "DEFER")


def test_supported_stage_two_blocking_zero_reuse_invocation_counts_and_infra_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    base_oid = _init_eval_repo(repo)
    sandbox = _make_sandbox(repo, tmp_path)
    policy, binding, policy_sha = _make_policy_and_binding()
    spec = _make_spec(allowed_paths=["src/"])

    # Pre-populate RuntimeStore with a matching verified run to prove zero cache reuse!
    store = RuntimeStore(tmp_path / "runtime.db")
    store.close()
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret_must_never_enter_replay")

    good_patch = _make_patch_for_file(
        repo,
        "src/solver.py",
        "def predict(scenario: str, seed: int) -> dict:\n"
        "    if scenario == 's_ok':\n"
        "        return {'value': 0.85}\n"
        "    return {'value': 0.80}\n",
    )
    cmd = (
        f"{sys.executable} -c "
        "\"import json, os, sys; sys.path.insert(0, '.'); "
        "from src.solver import predict; "
        "print(json.dumps(predict(os.environ['FORGECRUISE_REPLAY_SCENARIO'], "
        "int(os.environ['FORGECRUISE_REPLAY_SEED']))))\""
    )
    plan = ReplayEvaluationPlan(
        plan_id="plan-supported",
        scenarios=(
            ScenarioFixture(scenario_id="s_ok", command=cmd, seeds=(0, 1)),
            ScenarioFixture(scenario_id="s_hard", command=cmd, seeds=(0,)),
        ),
        metric_name="accuracy",
        unit="ratio",
        direction="maximize",
        min_effect=0.10,
    )
    budget = ResearchBudget(wall_seconds=120)
    base_contract = ResearchContract(
        question="Improve solver accuracy",
        backend="opt-backend",
        policy_sha=policy_sha,
        budget=budget,
        task=OptimizationTask(
            metric_name="accuracy",
            unit="ratio",
            direction="maximize",
            min_effect=0.10,
            evaluation_plan_sha=plan.compute_seal_sha(),
        ),
        stage_two="none",
    )
    req = ResearchRequest(
        project_id="demo",
        spec_id="SPIKE-010",
        run_id="run-016",
        attempt_id="att-run-016-e1",
        epoch=1,
        spec_sha=compute_spec_sha(spec),
        base_oid=base_oid,
        input_manifest_sha=DIGEST_INPUT,
        effective_budget=budget,
        contract=base_contract,
    )
    sealed = _seal_bundle_fixture(
        tmp_path,
        tag="supported",
        request=req,
        patch_text=good_patch,
        trials=[
            ExperimentTrial(
                trial_id="t-good",
                seq=1,
                state="completed",
                claimed_score=0.83,
                scenario_ids=("s_ok", "s_hard"),
            )
        ],
    )

    guarded = _CountingQualifiedDockerReplayExecutor()
    changed = audit_research_bundle(
        request=req,
        spec=spec.model_copy(update={"allowed_paths": ["src/", "other/"]}),
        sealed_bundle=sealed,
        policy=policy,
        sandbox=sandbox,
        verify_executor=guarded,
        evaluation_plan=plan,
        backend_binding=binding,
    )
    assert changed.verdict.finding == "invalid"
    assert "spec_sha" in str(changed.integrity_errors)
    contradictory = req.model_copy(
        update={
            "contract": base_contract.model_copy(
                update={"task": base_contract.task.model_copy(update={"direction": "minimize"})}
            )
        }
    )
    contradictory_bundle = _seal_bundle_fixture(
        tmp_path,
        tag="wrong-direction",
        request=contradictory,
        patch_text=good_patch,
        trials=list(sealed.bundle.trials),
    )
    invalid = audit_research_bundle(
        request=contradictory,
        spec=spec,
        sealed_bundle=contradictory_bundle,
        policy=policy,
        sandbox=sandbox,
        verify_executor=guarded,
        evaluation_plan=plan,
        backend_binding=binding,
    )
    assert invalid.verdict.finding == "invalid"
    assert "metric mismatch" in str(invalid.integrity_errors)
    assert not guarded.calls

    # Run audit TWICE with the same executor to verify ZERO verification cache reuse!
    executor = _CountingQualifiedDockerReplayExecutor()
    res1 = audit_research_bundle(
        request=req,
        spec=spec,
        sealed_bundle=sealed,
        policy=policy,
        sandbox=sandbox,
        verify_executor=executor,
        search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
        backend_binding=binding,
        evaluation_plan=plan,
    )
    assert res1.verdict.finding == "supported"
    assert res1.verdict.reusable_patch is True
    assert res1.promote_blocked_by_stage_two is False
    assert "PROMOTE" in res1.admissible_actions
    assert res1.metric_summary is not None
    assert res1.metric_summary.baseline_invocations == 3
    assert res1.metric_summary.candidate_invocations == 3
    assert len(executor.calls) == 6
    # Verify zero host credentials and zero cache_dir in every replay request.
    for call in executor.calls:
        assert "GITHUB_TOKEN" not in call.env
        assert call.cache_dir is None
        assert call.verify_cache_dir is None
        assert call.changed_files_manifest is None

    res2 = audit_research_bundle(
        request=req,
        spec=spec,
        sealed_bundle=sealed,
        policy=policy,
        sandbox=sandbox,
        verify_executor=executor,
        search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
        backend_binding=binding,
        evaluation_plan=plan,
    )
    assert res2.verdict.finding == "supported"
    assert len(executor.calls) == 12  # Freshly re-executed all 6 invocations!

    # `stage_two == "external_attestation_required"` blocks reusable_patch and PROMOTE.
    req_stage2 = req.model_copy(
        update={
            "contract": base_contract.model_copy(
                update={"stage_two": "external_attestation_required"}
            )
        }
    )
    sealed_s2 = _seal_bundle_fixture(
        tmp_path,
        tag="supported-stage2",
        request=req_stage2,
        patch_text=good_patch,
        trials=[
            ExperimentTrial(
                trial_id="t-good",
                seq=1,
                state="completed",
                claimed_score=0.83,
                scenario_ids=("s_ok", "s_hard"),
            )
        ],
    )
    res_s2 = audit_research_bundle(
        request=req_stage2,
        spec=spec,
        sealed_bundle=sealed_s2,
        policy=policy,
        sandbox=sandbox,
        verify_executor=_CountingQualifiedDockerReplayExecutor(),
        search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
        backend_binding=binding,
        evaluation_plan=plan,
    )
    assert res_s2.verdict.finding == "supported"
    assert res_s2.verdict.reusable_patch is False
    assert res_s2.promote_blocked_by_stage_two is True
    assert "PROMOTE" not in res_s2.admissible_actions

    # Controller infrastructure outage raises ResearchAuditInfraError (CIRCUIT_BREAKER_TRIPPED).
    infra_exec = _CountingQualifiedDockerReplayExecutor(raise_infra_error=True)
    with pytest.raises(ResearchAuditInfraError) as exc_info:
        audit_research_bundle(
            request=req,
            spec=spec,
            sealed_bundle=sealed,
            policy=policy,
            sandbox=sandbox,
            verify_executor=infra_exec,
            search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
            backend_binding=binding,
            evaluation_plan=plan,
        )
    assert exc_info.value.recommended_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED


def test_controller_holdout_prediction_scoring_and_strict_invalid_over_falsified_precedence(
    tmp_path: Path,
) -> None:
    """Verify holdout labels stay controller-private and `invalid` beats `falsified`."""
    repo = tmp_path / "repo"
    base_oid = _init_eval_repo(repo)
    sandbox = _make_sandbox(repo, tmp_path)
    policy, binding, policy_sha = _make_policy_and_binding()
    spec = _make_spec(allowed_paths=["src/"])

    # 1. Controller-owned holdout prediction scoring: candidate emits predictions only.
    pred_cmd = (
        f"{sys.executable} -c "
        '"import json, os; '
        "role = os.environ['FORGECRUISE_REPLAY_ROLE']; "
        "preds = {'q1': 'A', 'q2': 'wrong'} if role == 'baseline' else {'q1': 'A', 'q2': 'B'}; "
        "print(json.dumps({'predictions': preds}))\""
    )
    holdout_plan = ReplayEvaluationPlan(
        plan_id="plan-holdout",
        scenarios=(
            ScenarioFixture(
                scenario_id="s_holdout",
                command=pred_cmd,
                holdout_labels={"expected_predictions": {"q1": "A", "q2": "B"}},
            ),
        ),
        metric_name="holdout_accuracy",
        unit="ratio",
        direction="maximize",
        min_effect=0.25,
    )
    budget = ResearchBudget(wall_seconds=60)
    req_holdout = ResearchRequest(
        project_id="demo",
        spec_id="SPIKE-010",
        run_id="run-017",
        attempt_id="att-run-017-e1",
        epoch=1,
        spec_sha=compute_spec_sha(spec),
        base_oid=base_oid,
        input_manifest_sha=DIGEST_INPUT,
        effective_budget=budget,
        contract=ResearchContract(
            question="Improve holdout accuracy without seeing labels",
            backend="opt-backend",
            policy_sha=policy_sha,
            budget=budget,
            task=FeasibilityTask(
                baseline_h0="H0",
                intervention_h1="H1",
                falsifier="Accuracy drops",
                evaluation_plan_sha=holdout_plan.compute_seal_sha(),
            ),
        ),
    )
    sealed_holdout = _seal_bundle_fixture(
        tmp_path,
        tag="holdout-ok",
        request=req_holdout,
        patch_text=None,
        trials=[
            ExperimentTrial(trial_id="t-h1", seq=1, state="completed", scenario_ids=("s_holdout",))
        ],
        task_mode="C",
    )
    res_holdout = audit_research_bundle(
        request=req_holdout,
        spec=spec,
        sealed_bundle=sealed_holdout,
        policy=policy,
        sandbox=sandbox,
        verify_executor=_CountingQualifiedDockerReplayExecutor(),
        search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
        backend_binding=binding,
        evaluation_plan=holdout_plan,
    )
    assert res_holdout.verdict.finding == "supported"
    assert res_holdout.metric_summary is not None
    assert res_holdout.metric_summary.baseline_mean == pytest.approx(0.5)
    assert res_holdout.metric_summary.candidate_mean == pytest.approx(1.0)
    assert res_holdout.metric_summary.effect == pytest.approx(0.5)

    # 2. Strict precedence: scenario 1 falsifies AND scenario 2 crashes -> MUST be `invalid`.
    mixed_cmd = (
        f"{sys.executable} -c "
        '"import json, os, sys; '
        "role = os.environ['FORGECRUISE_REPLAY_ROLE']; "
        "sc = os.environ['FORGECRUISE_REPLAY_SCENARIO']; "
        "sys.exit(2) if (role == 'candidate' and sc == 's_crash') else "
        "print(json.dumps({'value': 10.0 if role == 'baseline' else 999.0}))\""
    )
    mixed_plan = ReplayEvaluationPlan(
        plan_id="plan-precedence",
        scenarios=(
            ScenarioFixture(
                scenario_id="s_falsify",
                command=mixed_cmd,
                holdout_labels={"falsifier_above": 100.0},
            ),
            ScenarioFixture(scenario_id="s_crash", command=mixed_cmd),
        ),
        metric_name="latency",
        unit="ms",
        direction="minimize",
        min_effect=1.0,
    )
    req_mixed = req_holdout.model_copy(
        update={
            "contract": req_holdout.contract.model_copy(
                update={
                    "task": FeasibilityTask(
                        baseline_h0="H0",
                        intervention_h1="H1",
                        falsifier="latency > 100ms",
                        evaluation_plan_sha=mixed_plan.compute_seal_sha(),
                    )
                }
            )
        }
    )
    sealed_mixed = _seal_bundle_fixture(
        tmp_path,
        tag="precedence-mixed",
        request=req_mixed,
        patch_text=None,
        trials=[
            ExperimentTrial(
                trial_id="t-m1",
                seq=1,
                state="completed",
                scenario_ids=("s_falsify", "s_crash"),
            )
        ],
        task_mode="C",
    )
    res_mixed = audit_research_bundle(
        request=req_mixed,
        spec=spec,
        sealed_bundle=sealed_mixed,
        policy=policy,
        sandbox=sandbox,
        verify_executor=_CountingQualifiedDockerReplayExecutor(),
        search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
        backend_binding=binding,
        evaluation_plan=mixed_plan,
    )
    assert res_mixed.verdict.finding == "invalid"
    assert res_mixed.admissible_actions == ("DROP", "DEFER")


def test_audit_policy_sha_enforced_without_binding_arg_and_no_silent_host_downgrade(
    tmp_path: Path,
) -> None:
    """Regressions f12 & f13: verify policy_sha and isolated binding without optional args."""
    repo = tmp_path / "repo"
    base_oid = _init_eval_repo(repo)
    sandbox = _make_sandbox(repo, tmp_path)
    policy, _binding, _policy_sha = _make_policy_and_binding()
    spec = _make_spec(allowed_paths=["src/"])

    plan = ReplayEvaluationPlan(
        plan_id="plan-f12-f13",
        scenarios=(ScenarioFixture(scenario_id="s_ok", command="true"),),
        metric_name="accuracy",
        unit="ratio",
        direction="maximize",
        min_effect=0.05,
    )
    budget = ResearchBudget(wall_seconds=60)
    # Forged policy_sha that does NOT match policy + policy.backend_bindings["opt-backend"]!
    forged_req = ResearchRequest(
        project_id="demo",
        spec_id="SPIKE-010",
        run_id="run-018",
        attempt_id="att-run-018-e1",
        epoch=1,
        spec_sha=compute_spec_sha(spec),
        base_oid=base_oid,
        input_manifest_sha=DIGEST_INPUT,
        effective_budget=budget,
        contract=ResearchContract(
            question="Forged policy_sha must be caught without optional args",
            backend="opt-backend",
            policy_sha="0" * 64,
            budget=budget,
            task=FeasibilityTask(
                baseline_h0="H0",
                intervention_h1="H1",
                falsifier="F",
                evaluation_plan_sha=plan.compute_seal_sha(),
            ),
        ),
    )
    sealed = _seal_bundle_fixture(
        tmp_path,
        tag="f12-forged-policy",
        request=forged_req,
        patch_text=None,
        trials=[ExperimentTrial(trial_id="t-1", seq=1, state="completed", scenario_ids=("s_ok",))],
        task_mode="C",
    )

    # f13: Omitting search_isolation (or passing TRUSTED_LOCAL) for an ISOLATED_CONTAINER binding
    # when require_isolated_for_untrusted=False MUST STILL refuse HostVerifyExecutor!
    permissive_policy = policy.model_copy(update={"require_isolated_for_untrusted": False})
    with pytest.raises(ReplayIsolationError, match="HostVerifyExecutor"):
        audit_research_bundle(
            request=forged_req,
            spec=spec,
            sealed_bundle=sealed,
            policy=permissive_policy,
            sandbox=sandbox,
            verify_executor=HostVerifyExecutor(),
            evaluation_plan=plan,
        )
    with pytest.raises(ReplayIsolationError, match="conflicts with backend binding"):
        audit_research_bundle(
            request=forged_req,
            spec=spec,
            sealed_bundle=sealed,
            policy=permissive_policy,
            sandbox=sandbox,
            verify_executor=HostVerifyExecutor(),
            search_isolation=ResearchIsolationMode.TRUSTED_LOCAL,
            evaluation_plan=plan,
        )

    # f12: Omitting expected_policy_sha and backend_binding still catches forged policy_sha!
    executor = _CountingQualifiedDockerReplayExecutor()
    res_forged = audit_research_bundle(
        request=forged_req,
        spec=spec,
        sealed_bundle=sealed,
        policy=policy,
        sandbox=sandbox,
        verify_executor=executor,
        evaluation_plan=plan,
    )
    assert res_forged.verdict.finding == "invalid"
    assert "policy_sha" in res_forged.verdict.rationale
    assert len(executor.calls) == 0


def test_audit_handles_untrusted_numeric_overflow_and_nul_bytes_without_crashing(
    tmp_path: Path,
) -> None:
    """Regressions f14 & f15: huge ints, float64 overflow, and NUL bytes classify cleanly."""
    repo = tmp_path / "repo"
    base_oid = _init_eval_repo(repo)
    sandbox = _make_sandbox(repo, tmp_path)
    policy, binding, policy_sha = _make_policy_and_binding()
    spec = _make_spec(allowed_paths=["src/"])
    budget = ResearchBudget(wall_seconds=60)

    def _run_case(tag: str, cmd: str, seeds: tuple[int, ...] = (0,)) -> str:
        plan = ReplayEvaluationPlan(
            plan_id=f"plan-{tag}",
            scenarios=(ScenarioFixture(scenario_id="s1", command=cmd, seeds=seeds),),
            metric_name="score",
            unit="ratio",
            direction="maximize",
            min_effect=0.1,
        )
        req = ResearchRequest(
            project_id="demo",
            spec_id="SPIKE-010",
            run_id="run-019",
            attempt_id=f"att-{tag}-e1",
            epoch=1,
            spec_sha=compute_spec_sha(spec),
            base_oid=base_oid,
            input_manifest_sha=DIGEST_INPUT,
            effective_budget=budget,
            contract=ResearchContract(
                question=f"Adversarial case {tag}",
                backend="opt-backend",
                policy_sha=policy_sha,
                budget=budget,
                task=FeasibilityTask(
                    baseline_h0="H0",
                    intervention_h1="H1",
                    falsifier="F",
                    evaluation_plan_sha=plan.compute_seal_sha(),
                ),
            ),
        )
        sealed = _seal_bundle_fixture(
            tmp_path,
            tag=tag,
            request=req,
            patch_text=None,
            trials=[
                ExperimentTrial(trial_id="t-1", seq=1, state="completed", scenario_ids=("s1",))
            ],
            task_mode="C",
        )
        res = audit_research_bundle(
            request=req,
            spec=spec,
            sealed_bundle=sealed,
            policy=policy,
            sandbox=sandbox,
            verify_executor=_CountingQualifiedDockerReplayExecutor(),
            search_isolation=ResearchIsolationMode.ISOLATED_CONTAINER,
            backend_binding=binding,
            evaluation_plan=plan,
        )
        assert "\x00" not in res.verdict.rationale
        return res.verdict.finding

    # f14a: Huge JSON integer (10**309) causing float() OverflowError -> invalid.
    cmd_huge_int = (
        f"{sys.executable} -c "
        "\"import os; role = os.environ['FORGECRUISE_REPLAY_ROLE']; "
        "print('{\\\"value\\\": ' + ('1' if role == 'baseline' else '1' + '0'*309) + '}')\""
    )
    assert _run_case("huge-int", cmd_huge_int) == "invalid"

    # f14b: Large finite values (1e200 vs 0.0 across 2 seeds) -> scaled CI never overflows!
    cmd_large_var = (
        f"{sys.executable} -c "
        "\"import json, os; role = os.environ['FORGECRUISE_REPLAY_ROLE']; "
        "seed = int(os.environ['FORGECRUISE_REPLAY_SEED']); "
        "v = 0.0 if role == 'baseline' else (1e200 if seed == 0 else 0.0); "
        "print(json.dumps({'value': v}))\""
    )
    assert _run_case("large-var", cmd_large_var, seeds=(0, 1)) in {"inconclusive", "invalid"}

    # f14c: Paired subtraction overflow (1e308 - (-1e308) == inf) -> invalid (no ValueError crash).
    cmd_sub_ovf = (
        f"{sys.executable} -c "
        "\"import json, os; role = os.environ['FORGECRUISE_REPLAY_ROLE']; "
        "v = -1e308 if role == 'baseline' else 1e308; "
        "print(json.dumps({'value': v}))\""
    )
    assert _run_case("sub-overflow", cmd_sub_ovf, seeds=(0, 1)) == "invalid"

    # f15a: Candidate exits non-zero with NUL bytes in stderr -> sanitized invalid (no crash).
    cmd_stderr_nul = (
        f"{sys.executable} -c "
        "\"import os, sys; role = os.environ['FORGECRUISE_REPLAY_ROLE']; "
        "sys.stdout.write('{\\\"value\\\": 1.0}\\n') if role == 'baseline' else "
        "(sys.stderr.buffer.write(b'boom\\x00err\\n'), sys.exit(1))\""
    )
    assert _run_case("stderr-nul", cmd_stderr_nul) == "invalid"

    # f15b: Candidate emits escaped \u0000 in falsifier_reason -> sanitized falsified (no crash).
    cmd_json_nul = (
        f"{sys.executable} -c "
        "\"import json, os; role = os.environ['FORGECRUISE_REPLAY_ROLE']; "
        "out = {'value': 1.0} if role == 'baseline' else "
        "{'value': 0.1, 'falsifier_triggered': True, 'falsifier_reason': 'bad\\x00reason'}; "
        'print(json.dumps(out))"'
    )
    assert _run_case("json-nul", cmd_json_nul) == "falsified"


@pytest.mark.parametrize("mode", ["100644", "120000"])
def test_finalist_cannot_write_below_gitlink(tmp_path: Path, mode: str) -> None:
    from forgecruise.research.audit import _evaluate_finalist_hard_boundary

    repo = tmp_path / "repo"
    oid = _init_eval_repo(repo)
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{oid},vendor/sub")
    _git(repo, "commit", "-m", "pin submodule")
    patch = _make_patch_for_file(repo, "src/solver.py", "# legitimate edit\n")
    patch += (
        "diff --git a/vendor/sub/hidden b/vendor/sub/hidden\n"
        f"new file mode {mode}\n"
        "--- /dev/null\n+++ b/vendor/sub/hidden\n@@ -0,0 +1 @@\n"
        "+../../../outside\n\\ No newline at end of file\n"
    )
    boundary, error = _evaluate_finalist_hard_boundary(
        _make_sandbox(repo, tmp_path),
        base_oid=_git(repo, "rev-parse", "HEAD"),
        spec=_make_spec(),
        patch_bytes=patch.encode(),
        extra_protected_paths=["vendor/"],
    )
    assert error or (boundary is not None and not boundary.passed)


def test_boundary_checkout_io_error_is_infrastructure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forgecruise.research.audit import _evaluate_finalist_hard_boundary

    repo = tmp_path / "repo"
    oid = _init_eval_repo(repo)

    def unavailable(*args: object, **kwargs: object) -> None:
        raise PermissionError("scratch inaccessible")

    monkeypatch.setattr(GitWorktreeSandbox, "detached_checkout", unavailable)
    with pytest.raises(ResearchAuditInfraError, match="scratch inaccessible"):
        _evaluate_finalist_hard_boundary(
            _make_sandbox(repo, tmp_path), base_oid=oid, spec=_make_spec(), patch_bytes=b"patch"
        )


def test_unpaired_surrogate_replay_rejected_before_hashing() -> None:
    from forgecruise.research.exchange import ExchangeValidationError, parse_untrusted_json_bytes

    with pytest.raises(ExchangeValidationError, match="surrogate"):
        parse_untrusted_json_bytes(b'{"falsifier_reason":"\\ud800"}')
