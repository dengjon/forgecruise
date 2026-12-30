"""Offline ResearchBackend conformance suite for Autoresearch, Evolve, and Discovery adapters."""

from __future__ import annotations

import hashlib
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml
from forgecruise.config import (
    HostKind,
    ProjectConfig,
    ResearchBackendBinding,
    ResearchIsolationMode,
    ResearchPolicyConfig,
    RunnerKind,
    VerifyExecutorConfig,
    VerifyExecutorMode,
    local_overrides_path,
    resolve_workspace,
    save_config,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.engine.research_lane import ResearchPathsContext
from forgecruise.factory import (
    REGISTERED_RESEARCH_BACKENDS,
    build_research_backend_factory,
)
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    NeedsHumanGate,
    RunPhase,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.ports import ResearchBackend, ResearchLookupUncertainError
from forgecruise.research.adapters import (
    AutoresearchAdapter,
    DiscoveryAdapter,
    OpenEvolveAdapter,
    ShinkaEvolveAdapter,
    create_registered_research_adapter,
    extract_discovery_claim_from_bundle,
    hash_opaque_checkpoint_file,
    parse_autoresearch_results_tsv,
)
from forgecruise.research.audit import audit_research_bundle
from forgecruise.research.budget import ResearchBudgetAllocator
from forgecruise.research.exchange import (
    ExchangeSeqConflictError,
    ExchangeValidationError,
    StagedExchangePaths,
    compute_input_manifest_sha,
    stage_research_exchange,
)
from forgecruise.research.models import (
    DiscoveryTask,
    OptimizationTask,
    ResearchBudget,
    ResearchContract,
    ResearchRequest,
    compute_research_policy_sha,
    compute_research_request_sha,
)
from forgecruise.research.process import (
    ResearchIsolationViolationError,
    ResearchLaunchError,
)
from forgecruise.runners.mock import MockRunner
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.verify_executors import (
    DockerRunVerifyExecutor,
    HostVerifyExecutor,
    ReplayIsolationError,
)
from forgecruise.workspace import GitWorktreeSandbox

DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
DIGEST_C = "c" * 64
PINNED_IMAGE = f"ghcr.io/example/research-adapter@sha256:{'d' * 64}"
IMAGE_ID = f"sha256:{'d' * 64}"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "app").mkdir()
    (repo / "app" / "model.py").write_text(
        "def predict(x):\n    # baseline linear coefficient\n    return x * 1.0\n",
        encoding="utf-8",
    )
    (repo / "docs").mkdir()
    (repo / "docs" / "notes.md").write_text(
        "# Architecture Notes\nLine 2: parser uses recursive descent.\nLine 3: cache is off.\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    return repo


def _write_exe(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def _stage_request(
    *,
    repo: Path,
    exchange_root: Path,
    base_oid: str,
    backend: str,
    policy_sha: str,
    mode: str = "B",
    attempt_id: str = "att-run-001-e1",
    wall_seconds: int = 60,
    trials: int = 10,
    parallelism: int = 1,
    source_set_sha: str | None = None,
) -> tuple[ResearchRequest, StagedExchangePaths]:
    program_md = "# Research Program\nOptimize predict cleanly.\n"
    if mode == "A":
        # Compute snapshot sha first via staging placeholder
        placeholder_task = DiscoveryTask(
            decision_blocked="Choose parser caching strategy",
            source_set_sha=source_set_sha or DIGEST_A,
            rubric_sha=DIGEST_B,
        )
        public_plan: dict[str, Any] = {
            "mode": "A",
            "source_set_sha": placeholder_task.source_set_sha,
            "rubric_sha": DIGEST_B,
        }
        plan_commitments = {
            "source_set_sha": placeholder_task.source_set_sha,
            "rubric_sha": DIGEST_B,
        }
        task: Any = placeholder_task
    else:
        task = OptimizationTask(
            metric_name="val_bpb",
            unit="bpb",
            direction="minimize",
            min_effect=0.05,
            evaluation_plan_sha=DIGEST_A,
        )
        public_plan = {"mode": "B", "evaluation_plan_sha": DIGEST_A}
        plan_commitments = {"evaluation_plan_sha": DIGEST_A}

    budget = ResearchBudget(
        wall_seconds=wall_seconds,
        trials=trials,
        parallelism=parallelism,
        output_bytes=4 * 1024 * 1024,
    )
    contract = ResearchContract(
        question="Improve target metric or frame design decision",
        backend=backend,
        policy_sha=policy_sha,
        budget=budget,
        task=task,
    )
    tmp_req = ResearchRequest(
        project_id="demo",
        spec_id="SPIKE-086",
        run_id="run-001",
        attempt_id=attempt_id,
        epoch=1,
        spec_sha=DIGEST_A,
        base_oid=base_oid,
        input_manifest_sha=DIGEST_C,
        effective_budget=budget,
        contract=contract,
        plan_commitments=plan_commitments,
    )
    first = stage_research_exchange(
        exchange_root,
        request=tmp_req,
        repo_root=repo,
        program_md=program_md,
        public_plan=public_plan,
        verify_input_manifest=False,
    )
    if mode == "A" and source_set_sha is None:
        actual_src_sha = first.snapshot_sha
        task = DiscoveryTask(
            decision_blocked="Choose parser caching strategy",
            source_set_sha=actual_src_sha,
            rubric_sha=DIGEST_B,
        )
        contract = contract.model_copy(update={"task": task})
        public_plan = {
            "mode": "A",
            "source_set_sha": actual_src_sha,
            "rubric_sha": DIGEST_B,
        }
        plan_commitments = {"source_set_sha": actual_src_sha, "rubric_sha": DIGEST_B}
        tmp_req = tmp_req.model_copy(
            update={"contract": contract, "plan_commitments": plan_commitments}
        )

    input_sha = compute_input_manifest_sha(
        snapshot_sha=first.snapshot_sha,
        program_md=program_md,
        public_plan=public_plan,
    )
    final_req = tmp_req.model_copy(update={"input_manifest_sha": input_sha})
    staged = stage_research_exchange(
        exchange_root,
        request=final_req,
        repo_root=repo,
        program_md=program_md,
        public_plan=public_plan,
        verify_input_manifest=True,
    )
    return final_req, staged


def _wait_terminal(adapter: ResearchBackend, job_handle: str, timeout: float = 10.0) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = adapter.status(job_handle)
        if job.state in {"succeeded", "failed", "cancelled"}:
            return job
        time.sleep(0.03)
    raise TimeoutError(f"Job {job_handle} did not finish within {timeout}s")


def _write_autoresearch_fixture(script_path: Path, *, mode: str = "ok") -> Path:
    body = f"""
import json, os, subprocess, sys, time
from pathlib import Path

scratch = Path(os.environ["FORGECRUISE_RESEARCH_SCRATCH_DIR"])
cfg = json.loads((scratch / "autoresearch_config.json").read_text(encoding="utf-8"))
repo = scratch / cfg["repo_relpath"]
tsv = scratch / cfg["results_tsv_relpath"]
mode = {mode!r}

if mode == "sleep":
    tsv.write_text("commit\\tval_bpb\\tmemory_gb\\tstatus\\tdescription\\n", encoding="utf-8")
    time.sleep(30)
    sys.exit(0)

if mode == "malformed":
    tsv.write_text(
        "commit\\tval_bpb\\tstatus\\n"
        "abc123\\tNaN\\tkeep\\n",
        encoding="utf-8",
    )
    sys.exit(0)

if mode == "excess_trials":
    lines = ["commit\\tval_bpb\\tstatus\\tdescription"]
    for i in range(1, 20):
        lines.append(f"c{{i}}\\t{{1.0 - i*0.01:.3f}}\\tdiscard\\ttrial {{i}}")
    tsv.write_text("\\n".join(lines) + "\\n", encoding="utf-8")
    sys.exit(0)

# Verify disconnected scratch repo has zero remotes
rem = subprocess.run(["git", "remote"], cwd=repo, capture_output=True, text=True, check=True)
assert rem.stdout.strip() == "", f"unexpected remote: {{rem.stdout}}"

base_commit = cfg["baseline_commit"]

# Commit winning improvement inside scratch repo
model = repo / "app" / "model.py"
model.write_text(
    "def predict(x):\\n    # tuned coefficient\\n    return x * 2.5\\n",
    encoding="utf-8",
)
subprocess.run(["git", "add", "app/model.py"], cwd=repo, check=True)
subprocess.run(["git", "commit", "-m", "improve predict"], cwd=repo, check=True)
win_commit = subprocess.run(
    ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
).stdout.strip()

tsv_content = (
    "commit\\tval_bpb\\tmemory_gb\\tstatus\\tdescription\\n"
    f"{{base_commit}}\\t1.200\\t2.0\\tbaseline\\tbaseline snapshot\\n"
    f"{{win_commit}}\\t0.980\\t2.1\\tkeep\\ttuned coefficient\\n"
    "deadbeef\\t1.350\\t2.2\\tdiscard\\tworse lr\\n"
    "00000000\\t-\\t0.0\\tcrash\\toom error\\n"
)
tsv.write_text(tsv_content, encoding="utf-8")
"""
    return _write_exe(script_path, body)


def _write_evolve_fixture(
    script_path: Path,
    *,
    lineage_name: str,
    mode: str = "ok",
) -> Path:
    body = f"""
import json, os, sys, time
from pathlib import Path

scratch = Path(os.environ["FORGECRUISE_RESEARCH_SCRATCH_DIR"])
mode = {mode!r}
lineage_path = scratch / {lineage_name!r}

if mode == "sleep":
    time.sleep(30)
    sys.exit(0)

if mode == "malformed":
    lineage_path.write_text('{{"trial_id": "e1", "score": NaN}}\\n', encoding="utf-8")
    sys.exit(0)

if mode == "cycle":
    rows = [
        {{"trial_id": "e1", "parent_id": "e2", "state": "completed", "score": 0.9}},
        {{"trial_id": "e2", "parent_id": "e1", "state": "completed", "score": 0.8}},
    ]
    lineage_path.write_text(
        "".join(json.dumps(r) + "\\n" for r in rows), encoding="utf-8"
    )
    sys.exit(0)

if mode == "worker_overflow":
    rows = [
        {{"trial_id": "e1", "state": "completed", "score": 0.9, "active_workers": 9}},
    ]
    lineage_path.write_text(
        "".join(json.dumps(r) + "\\n" for r in rows), encoding="utf-8"
    )
    sys.exit(0)

# Write an opaque binary checkpoint with deliberate invalid pickle bytes (must NEVER deserialize!)
ckpt = scratch / "checkpoint.pkl"
ckpt.write_bytes(b"\\x80\\x04NOT_A_VALID_PICKLE_OBJECT_PAYLOAD_RAW_BYTES")

rows = [
    {{
        "trial_id": "isl0-g0-root",
        "parent_id": None,
        "island_id": "island-0",
        "generation": 0,
        "worker_id": "w0",
        "active_workers": 2,
        "state": "completed",
        "score": 1.10,
    }},
    {{
        "trial_id": "isl0-g1-child",
        "parent_id": "isl0-g0-root",
        "island_id": "island-0",
        "generation": 1,
        "worker_id": "w1",
        "active_workers": 2,
        "state": "elite",
        "score": 0.85,
        "checkpoint_path": "checkpoint.pkl",
    }},
    {{
        "trial_id": "isl1-g1-pruned",
        "parent_id": "isl0-g0-root",
        "island_id": "island-1",
        "generation": 1,
        "worker_id": "w0",
        "active_workers": 2,
        "state": "culled",
        "score": 1.40,
    }},
]
lineage_path.write_text("".join(json.dumps(r) + "\\n" for r in rows), encoding="utf-8")

patch_text = (
    "diff --git a/app/model.py b/app/model.py\\n"
    "--- a/app/model.py\\n"
    "+++ b/app/model.py\\n"
    "@@ -1,3 +1,3 @@\\n"
    " def predict(x):\\n"
    "-    # baseline linear coefficient\\n"
    "-    return x * 1.0\\n"
    "+    # evolved coefficient\\n"
    "+    return x * 3.0\\n"
)
(scratch / "best_program.patch").write_text(patch_text, encoding="utf-8")
"""
    return _write_exe(script_path, body)


def _write_discovery_fixture(script_path: Path, *, mode: str = "ok") -> Path:
    body = f"""
import json, os, sys, time
from pathlib import Path

scratch = Path(os.environ["FORGECRUISE_RESEARCH_SCRATCH_DIR"])
mode = {mode!r}

if mode == "sleep":
    time.sleep(30)
    sys.exit(0)

if mode == "emit_patch":
    (scratch / "illegal.patch").write_text("diff --git a/x b/x\\n", encoding="utf-8")
    sys.exit(0)

if mode == "bad_citation":
    payload = {{
        "hypotheses": ["Status quo (no cache)", "LRU cache"],
        "includes_status_quo": True,
        "discriminating_test": "Benchmark cache hit ratio on 1k queries",
        "citations": [
            {{"path": "docs/notes.md", "start_line": 2, "end_line": 2, "excerpt": "HALLUCINATED"}}
        ],
    }}
    (scratch / "discovery_output.json").write_text(json.dumps(payload), encoding="utf-8")
    sys.exit(0)

if mode == "malformed":
    (scratch / "discovery_output.json").write_text("not-json{{", encoding="utf-8")
    sys.exit(0)

payload = {{
    "hypotheses": [
        "Status quo: keep cache disabled for deterministic memory footprint",
        "Alternative: enable bounded LRU cache for recursive descent ASTs",
    ],
    "includes_status_quo": True,
    "contradictions": [
        "docs/notes.md states cache is off while workload has repeated expressions."
    ],
    "discriminating_test": "Profile repeated parse latency on 500 pinned expressions.",
    "citations": [
        {{
            "location": "docs/notes.md:L2-L3",
            "quote": "parser uses recursive descent.",
        }},
        {{
            "path": "./app/model.py",
            "start_line": 1,
            "end_line": 3,
            "excerpt": "return x * 1.0",
        }},
    ],
}}
(scratch / "discovery_output.json").write_text(json.dumps(payload), encoding="utf-8")
"""
    return _write_exe(script_path, body)


def _write_preset(path: Path, text: str = "population: 8\nislands: 2\n") -> tuple[Path, str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = text.encode("utf-8")
    path.write_bytes(raw)
    path.chmod(0o644)
    return path, hashlib.sha256(raw).hexdigest()


# ---------------------------------------------------------------------------
# Unified ResearchBackend Conformance Suite Across All 4 Adapters
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "adapter_kind", ["autoresearch", "openevolve", "shinkaevolve", "discovery"]
)
def test_all_four_adapters_pass_unified_conformance_suite(
    tmp_path: Path,
    adapter_kind: str,
) -> None:
    """Validate protocol, idempotency, lookup, streaming, collect, and cancel for all 4 adapters."""
    repo = _init_repo(tmp_path / f"repo-{adapter_kind}")
    base_oid = _git(repo, "rev-parse", "HEAD")

    preset_path, preset_sha = _write_preset(tmp_path / f"preset-{adapter_kind}.yaml")
    if adapter_kind == "autoresearch":
        exe = _write_autoresearch_fixture(tmp_path / "run_ar.py")
        sleep_exe = _write_autoresearch_fixture(tmp_path / "sleep_ar.py", mode="sleep")
        rl: dict[str, Any] = {}
        mode = "B"
        parallelism = 1
    elif adapter_kind == "openevolve":
        exe = _write_evolve_fixture(tmp_path / "run_oe.py", lineage_name="openevolve_lineage.jsonl")
        sleep_exe = _write_evolve_fixture(
            tmp_path / "sleep_oe.py", lineage_name="openevolve_lineage.jsonl", mode="sleep"
        )
        rl = {"preset": str(preset_path), "preset_sha256": preset_sha, "max_workers": 2}
        mode = "B"
        parallelism = 2
    elif adapter_kind == "shinkaevolve":
        exe = _write_evolve_fixture(tmp_path / "run_se.py", lineage_name="shinka_lineage.jsonl")
        sleep_exe = _write_evolve_fixture(
            tmp_path / "sleep_se.py", lineage_name="shinka_lineage.jsonl", mode="sleep"
        )
        rl = {"preset": str(preset_path), "preset_sha256": preset_sha, "max_workers": 2}
        mode = "B"
        parallelism = 2
    else:
        exe = _write_discovery_fixture(tmp_path / "run_disc.py")
        sleep_exe = _write_discovery_fixture(tmp_path / "sleep_disc.py", mode="sleep")
        rl = {}
        mode = "A"
        parallelism = 1

    binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
        executable=str(exe),
        resource_limits=rl,
    )
    policy = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=[adapter_kind],
        max_budget=ResearchBudget(wall_seconds=120, trials=20, parallelism=4),
        require_isolated_for_untrusted=False,
        backend_bindings={adapter_kind: binding},
    )
    policy_sha = compute_research_policy_sha(backend=adapter_kind, policy=policy)
    req, staged = _stage_request(
        repo=repo,
        exchange_root=tmp_path / f"ex-{adapter_kind}",
        base_oid=base_oid,
        backend=adapter_kind,
        policy_sha=policy_sha,
        mode=mode,
        parallelism=parallelism,
    )
    req_sha = compute_research_request_sha(req)

    adapter = create_registered_research_adapter(
        backend_name=adapter_kind,
        policy=policy,
        state_root=tmp_path / f"state-{adapter_kind}",
        exchange_paths={req.attempt_id: staged},
    )
    assert isinstance(adapter, ResearchBackend)

    # 1. Confirmed absence before start
    assert adapter.lookup(req.attempt_id) is None

    # 2. Idempotent ensure_started
    job1 = adapter.ensure_started(req)
    job2 = adapter.ensure_started(req)
    assert job1.job_handle == job2.job_handle
    assert job1.request_sha == req_sha

    # 3. lookup mismatch raises ResearchLookupUncertainError
    with pytest.raises(ResearchLookupUncertainError):
        adapter.lookup(req.attempt_id, request_sha="f" * 64)

    # 4. Wait for completion & stream events
    done = _wait_terminal(adapter, job1.job_handle)
    assert done.state == "succeeded", done.detail

    streamed = adapter.events(job1.job_handle, after_seq=0)
    if mode == "B":
        assert len(streamed) >= 3
        assert adapter.events(job1.job_handle, after_seq=streamed[-1].seq) == ()

    # 5. Collect sealed bundle & verify adapter-specific invariants
    sealed = adapter.collect_sealed(job1.job_handle)  # type: ignore[attr-defined]
    bundle = adapter.collect(job1.job_handle)
    assert bundle.request_sha == req_sha
    assert sealed.bundle_sha

    if adapter_kind == "autoresearch":
        assert isinstance(adapter, AutoresearchAdapter)
        states = [t.state for t in bundle.trials]
        assert states == ["completed", "completed", "pruned", "failed"]
        assert bundle.trials[1].parent_trial_id == bundle.trials[0].trial_id
        assert bundle.finalist_patch_sha is not None
        patch_bytes = sealed.blob_paths[bundle.finalist_patch_sha].read_text(encoding="utf-8")
        assert "return x * 2.5" in patch_bytes
    elif adapter_kind in {"openevolve", "shinkaevolve"}:
        assert isinstance(adapter, (OpenEvolveAdapter, ShinkaEvolveAdapter))
        assert adapter.observed_parallelism(job1.job_handle) == 2
        by_id = {t.trial_id: t for t in bundle.trials}
        assert by_id["isl0-g1-child"].parent_trial_id == "isl0-g0-root"
        assert by_id["isl1-g1-pruned"].state == "pruned"
        assert bundle.finalist_patch_sha is not None
        # Verify opaque checkpoint was hashed without deserialization
        expected_ckpt_sha = hash_opaque_checkpoint_file(
            staged.scratch_dir / "checkpoint.pkl", root_dir=staged.scratch_dir
        )
        assert expected_ckpt_sha in by_id["isl0-g1-child"].evidence_digests
    else:
        assert isinstance(adapter, DiscoveryAdapter)
        assert bundle.finalist_patch_sha is None
        claim = extract_discovery_claim_from_bundle(sealed)
        assert claim is not None
        assert len(claim.hypotheses) == 2
        assert claim.includes_status_quo is True
        assert len(claim.citations) == 2
        # End-to-end Type A audit verifies citations deterministically!
        spec = SpecContract(
            id="SPIKE-086",
            slug="discovery-check",
            title="Discovery framing check",
            kind=SpecKind.SPIKE,
            status=SpecStatus.READY,
            spec_review=True,
            spec_approved=True,
            research=req.contract,
        )
        sandbox = GitWorktreeSandbox(
            repo,
            protected_paths=[],
            worktrees_root=tmp_path / "wt-disc",
            state_dir=tmp_path / "st-disc",
        )
        audit_res = audit_research_bundle(
            request=req,
            spec=spec,
            sealed_bundle=sealed,
            policy=policy,
            sandbox=sandbox,
            discovery_claim=claim,
            source_snapshot_dir=staged.snapshot_dir,
        )
        assert audit_res.verdict.finding == "framed", audit_res.verdict.rationale
        assert audit_res.verdict.reusable_patch is False

    # 6. Confirmed cancellation on a running job
    cancel_binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
        executable=str(sleep_exe),
        resource_limits=rl,
    )
    cancel_policy = policy.model_copy(update={"backend_bindings": {adapter_kind: cancel_binding}})
    cancel_req, cancel_staged = _stage_request(
        repo=repo,
        exchange_root=tmp_path / f"ex-cancel-{adapter_kind}",
        base_oid=base_oid,
        backend=adapter_kind,
        policy_sha=compute_research_policy_sha(backend=adapter_kind, policy=cancel_policy),
        mode=mode,
        attempt_id="att-run-002-e1",
        parallelism=parallelism,
    )
    cancel_adapter = create_registered_research_adapter(
        backend_name=adapter_kind,
        policy=cancel_policy,
        state_root=tmp_path / f"state-cancel-{adapter_kind}",
        exchange_paths={cancel_req.attempt_id: cancel_staged},
    )
    live_job = cancel_adapter.ensure_started(cancel_req)
    cancelled = cancel_adapter.cancel(live_job.job_handle, reason="conformance cancel test")
    assert cancelled.state == "cancelled"
    assert cancel_adapter.cancel(live_job.job_handle).state == "cancelled"


# ---------------------------------------------------------------------------
# Fail-Closed Security, Pinning, Isolation & Malformed Output Tests
# ---------------------------------------------------------------------------


def test_autoresearch_rejects_unbounded_flags_tampered_tsv_malformed_and_excess_trials(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path / "repo")
    base_oid = _git(repo, "rev-parse", "HEAD")

    # 1. Reject indefinite/overnight flags
    for bad_argv in (["--infinite"], ["--overnight"], ["--max-trials=0"], ["--timeout", "0"]):
        bad_binding = ResearchBackendBinding(
            isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
            executable=sys.executable,
            fixed_argv=bad_argv,
        )
        pol = ResearchPolicyConfig(
            enabled=True,
            allowed_backends=["autoresearch"],
            max_budget=ResearchBudget(wall_seconds=60, trials=5),
            require_isolated_for_untrusted=False,
            backend_bindings={"autoresearch": bad_binding},
        )
        with pytest.raises(ResearchLaunchError, match="unbounded"):
            create_registered_research_adapter(
                backend_name="autoresearch",
                policy=pol,
                state_root=tmp_path / "st-bad",
            )

    # 2. Malformed results.tsv (NaN score) fails closed on collect
    mal_exe = _write_autoresearch_fixture(tmp_path / "ar_mal.py", mode="malformed")
    mal_binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
        executable=str(mal_exe),
    )
    pol_mal = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["autoresearch"],
        max_budget=ResearchBudget(wall_seconds=60, trials=5),
        require_isolated_for_untrusted=False,
        backend_bindings={"autoresearch": mal_binding},
    )
    req, staged = _stage_request(
        repo=repo,
        exchange_root=tmp_path / "ex-mal",
        base_oid=base_oid,
        backend="autoresearch",
        policy_sha=compute_research_policy_sha(backend="autoresearch", policy=pol_mal),
        trials=5,
    )
    adapter = create_registered_research_adapter(
        backend_name="autoresearch",
        policy=pol_mal,
        state_root=tmp_path / "st-mal",
        exchange_paths={req.attempt_id: staged},
    )
    job = adapter.ensure_started(req)
    _wait_terminal(adapter, job.job_handle)
    with pytest.raises(ExchangeValidationError, match="non-finite"):
        adapter.collect(job.job_handle)

    # 3. Excess trials beyond hard trial budget fails closed
    exc_exe = _write_autoresearch_fixture(tmp_path / "ar_exc.py", mode="excess_trials")
    exc_binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
        executable=str(exc_exe),
    )
    pol_exc = pol_mal.model_copy(update={"backend_bindings": {"autoresearch": exc_binding}})
    req2, staged2 = _stage_request(
        repo=repo,
        exchange_root=tmp_path / "ex-exc",
        base_oid=base_oid,
        backend="autoresearch",
        policy_sha=compute_research_policy_sha(backend="autoresearch", policy=pol_exc),
        attempt_id="att-run-002-e1",
        trials=5,
    )
    adapter2 = create_registered_research_adapter(
        backend_name="autoresearch",
        policy=pol_exc,
        state_root=tmp_path / "st-exc",
        exchange_paths={req2.attempt_id: staged2},
    )
    job2 = adapter2.ensure_started(req2)
    _wait_terminal(adapter2, job2.job_handle)
    with pytest.raises(ExchangeValidationError, match="hard trial cap"):
        adapter2.collect(job2.job_handle)

    # 4. Historical mutation of results.tsv after streaming raises ExchangeSeqConflictError
    ok_exe = _write_autoresearch_fixture(tmp_path / "ar_ok.py", mode="ok")
    ok_binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
        executable=str(ok_exe),
    )
    pol_ok = pol_mal.model_copy(update={"backend_bindings": {"autoresearch": ok_binding}})
    req3, staged3 = _stage_request(
        repo=repo,
        exchange_root=tmp_path / "ex-tamper",
        base_oid=base_oid,
        backend="autoresearch",
        policy_sha=compute_research_policy_sha(backend="autoresearch", policy=pol_ok),
        attempt_id="att-run-003-e1",
        trials=10,
    )
    adapter3 = create_registered_research_adapter(
        backend_name="autoresearch",
        policy=pol_ok,
        state_root=tmp_path / "st-tamper",
        exchange_paths={req3.attempt_id: staged3},
    )
    job3 = adapter3.ensure_started(req3)
    _wait_terminal(adapter3, job3.job_handle)
    assert len(adapter3.events(job3.job_handle, after_seq=0)) == 4
    # Tamper with row 1 in results.tsv
    tsv_file = staged3.scratch_dir / "results.tsv"
    tsv_file.write_text(
        tsv_file.read_text(encoding="utf-8").replace("1.200", "9.999"), encoding="utf-8"
    )
    with pytest.raises(ExchangeSeqConflictError):
        adapter3.events(job3.job_handle, after_seq=2)

    # Direct parser rejects unrecognized status
    with pytest.raises(ExchangeValidationError, match="unrecognized status"):
        parse_autoresearch_results_tsv(
            b"commit\tval_bpb\tstatus\nabc\t1.0\tmystery\n", metric_name="val_bpb"
        )


def test_evolve_rejects_unpinned_presets_overrides_schedulers_cycles_and_worker_overflow(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path / "repo")
    base_oid = _git(repo, "rev-parse", "HEAD")
    preset_path, preset_sha = _write_preset(tmp_path / "reviewed.yaml")

    # 1. Missing preset / missing preset_sha256 / mismatched digest rejected
    for bad_rl, err_match in (
        ({}, "pinned reviewed preset"),
        ({"preset": str(preset_path)}, "preset_sha256"),
        ({"preset": str(preset_path), "preset_sha256": "0" * 64}, "preset digest mismatch"),
    ):
        b = ResearchBackendBinding(
            isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
            executable=sys.executable,
            resource_limits=bad_rl,
        )
        pol = ResearchPolicyConfig(
            enabled=True,
            allowed_backends=["openevolve"],
            max_budget=ResearchBudget(wall_seconds=60, parallelism=4),
            require_isolated_for_untrusted=False,
            backend_bindings={"openevolve": b},
        )
        with pytest.raises(ResearchLaunchError, match=err_match):
            create_registered_research_adapter(
                backend_name="openevolve", policy=pol, state_root=tmp_path / "st-p"
            )

    # 2. Arbitrary override and unmanaged child scheduler flags rejected
    for bad_flag, err_match in (
        ("--override=lr=0.1", "override"),
        ("--eval-script=/tmp/evil.py", "override"),
        ("--slurm", "scheduler"),
        ("--ray-address=auto", "scheduler"),
    ):
        b = ResearchBackendBinding(
            isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
            executable=sys.executable,
            fixed_argv=[bad_flag],
            resource_limits={"preset": str(preset_path), "preset_sha256": preset_sha},
        )
        pol = ResearchPolicyConfig(
            enabled=True,
            allowed_backends=["shinkaevolve"],
            max_budget=ResearchBudget(wall_seconds=60, parallelism=4),
            require_isolated_for_untrusted=False,
            backend_bindings={"shinkaevolve": b},
        )
        with pytest.raises(ResearchLaunchError, match=err_match):
            create_registered_research_adapter(
                backend_name="shinkaevolve", policy=pol, state_root=tmp_path / "st-f"
            )

    # 3. Cyclic lineage and worker overflow rejected on collect
    for mode, err_match in (
        ("cycle", "Cyclic parent_trial_id"),
        ("worker_overflow", "exceeded reserved parallelism cap"),
        ("malformed", "Non-finite"),
    ):
        exe = _write_evolve_fixture(
            tmp_path / f"oe_{mode}.py", lineage_name="openevolve_lineage.jsonl", mode=mode
        )
        b = ResearchBackendBinding(
            isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
            executable=str(exe),
            resource_limits={
                "preset": str(preset_path),
                "preset_sha256": preset_sha,
                "max_workers": 2,
            },
        )
        pol = ResearchPolicyConfig(
            enabled=True,
            allowed_backends=["openevolve"],
            max_budget=ResearchBudget(wall_seconds=60, trials=10, parallelism=2),
            require_isolated_for_untrusted=False,
            backend_bindings={"openevolve": b},
        )
        req, staged = _stage_request(
            repo=repo,
            exchange_root=tmp_path / f"ex-{mode}",
            base_oid=base_oid,
            backend="openevolve",
            policy_sha=compute_research_policy_sha(backend="openevolve", policy=pol),
            attempt_id=f"att-run-{mode}-e1",
            parallelism=2,
        )
        adapter = create_registered_research_adapter(
            backend_name="openevolve",
            policy=pol,
            state_root=tmp_path / f"st-{mode}",
            exchange_paths={req.attempt_id: staged},
        )
        job = adapter.ensure_started(req)
        _wait_terminal(adapter, job.job_handle)
        with pytest.raises(ExchangeValidationError, match=err_match):
            adapter.collect(job.job_handle)


def test_discovery_enforces_isolated_container_default_denied_egress_zero_patch_and_citations(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path / "repo")
    base_oid = _git(repo, "rev-parse", "HEAD")

    # 1. Refuses trusted_local when require_isolated_for_untrusted=True
    local_b = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
        executable=sys.executable,
    )
    strict_pol = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["discovery"],
        max_budget=ResearchBudget(wall_seconds=60),
        require_isolated_for_untrusted=True,
        backend_bindings={"discovery": local_b},
    )
    with pytest.raises(ResearchIsolationViolationError, match="isolated_container"):
        create_registered_research_adapter(
            backend_name="discovery", policy=strict_pol, state_root=tmp_path / "st-iso"
        )

    # 2. Refuses egress flags or resource_limits network/egress overrides by default
    for bad_kwargs in (
        {"fixed_argv": ["--online"]},
        {"fixed_argv": ["--network=bridge"]},
        {"resource_limits": {"network": "bridge"}},
        {"resource_limits": {"egress": "allow"}},
    ):
        egress_b = ResearchBackendBinding(
            isolation_mode=ResearchIsolationMode.ISOLATED_CONTAINER,
            image_digest=PINNED_IMAGE,
            **bad_kwargs,
        )
        egress_pol = strict_pol.model_copy(update={"backend_bindings": {"discovery": egress_b}})
        with pytest.raises(ResearchIsolationViolationError, match="default-denied egress"):
            create_registered_research_adapter(
                backend_name="discovery", policy=egress_pol, state_root=tmp_path / "st-eg"
            )

    # 3. Rejects emitted patch artifacts & hallucinated citations
    for mode, err_match in (
        ("emit_patch", "forbids patch/diff"),
        ("bad_citation", "excerpt mismatch"),
        ("malformed", "Malformed untrusted JSON"),
    ):
        exe = _write_discovery_fixture(tmp_path / f"disc_{mode}.py", mode=mode)
        b = ResearchBackendBinding(
            isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
            executable=str(exe),
        )
        pol = ResearchPolicyConfig(
            enabled=True,
            allowed_backends=["discovery"],
            max_budget=ResearchBudget(wall_seconds=60),
            require_isolated_for_untrusted=False,
            backend_bindings={"discovery": b},
        )
        req, staged = _stage_request(
            repo=repo,
            exchange_root=tmp_path / f"ex-disc-{mode}",
            base_oid=base_oid,
            backend="discovery",
            policy_sha=compute_research_policy_sha(backend="discovery", policy=pol),
            mode="A",
            attempt_id=f"att-disc-{mode}-e1",
        )
        adapter = create_registered_research_adapter(
            backend_name="discovery",
            policy=pol,
            state_root=tmp_path / f"st-disc-{mode}",
            exchange_paths={req.attempt_id: staged},
        )
        job = adapter.ensure_started(req)
        _wait_terminal(adapter, job.job_handle)
        with pytest.raises(ExchangeValidationError, match=err_match):
            adapter.collect(job.job_handle)


def test_factory_registry_and_paired_replay_isolation_fail_closed_before_invocation(
    tmp_path: Path,
) -> None:
    """Factory resolves registered kinds and fails closed when search or replay lacks isolation."""
    assert set(REGISTERED_RESEARCH_BACKENDS) == {
        "local_process",
        "container",
        "autoresearch",
        "openevolve",
        "shinkaevolve",
        "discovery",
    }

    repo = _init_repo(tmp_path / "factory-repo")
    preset_path, preset_sha = _write_preset(tmp_path / "factory-preset.yaml")
    ext_docs = tmp_path / "ext-docs"
    (ext_docs / "docs" / "experiments").mkdir(parents=True)
    (ext_docs / "docs" / "adr").mkdir(parents=True)

    save_config(
        repo,
        ProjectConfig(
            project_name="factory-demo",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            verify_executor=VerifyExecutorConfig(mode=VerifyExecutorMode.HOST),
            research_policy=ResearchPolicyConfig(
                enabled=True,
                allowed_backends=["autoresearch", "openevolve", "shinkaevolve", "discovery"],
                max_budget=ResearchBudget(wall_seconds=120, trials=10, parallelism=2),
                require_isolated_for_untrusted=True,
            ),
        ),
    )
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "research_policy": {
                    "experiments_docs_root": str(ext_docs),
                    "backend_bindings": {
                        "autoresearch": {
                            "isolation_mode": "isolated_container",
                            "image_digest": PINNED_IMAGE,
                        },
                        "openevolve": {
                            "isolation_mode": "isolated_container",
                            "image_digest": PINNED_IMAGE,
                            "resource_limits": {
                                "preset": str(preset_path),
                                "preset_sha256": preset_sha,
                            },
                        },
                        "shinkaevolve": {
                            "isolation_mode": "isolated_container",
                            "image_digest": PINNED_IMAGE,
                            "resource_limits": {
                                "preset": str(preset_path),
                                "preset_sha256": preset_sha,
                            },
                        },
                        "discovery": {
                            "isolation_mode": "isolated_container",
                            "image_digest": PINNED_IMAGE,
                        },
                    },
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    ctx = resolve_workspace(repo)
    # 1. HostVerifyExecutor paired with isolated_container Type B fails closed BEFORE dispatch!
    host_factory = build_research_backend_factory(
        ctx,
        verify_executor=HostVerifyExecutor(VerifyExecutorConfig(mode=VerifyExecutorMode.HOST)),
    )
    with pytest.raises(ReplayIsolationError):
        host_factory("autoresearch")
    with pytest.raises(ReplayIsolationError):
        host_factory("openevolve")

    # Discovery (Type A, no code replay) succeeds with isolated_container binding
    disc_adapter = host_factory("discovery")
    assert isinstance(disc_adapter, DiscoveryAdapter)

    # 2. Qualified DockerRunVerifyExecutor unlocks Type B adapters & validates policy_sha
    qualified_replay = DockerRunVerifyExecutor(
        VerifyExecutorConfig(
            mode=VerifyExecutorMode.DOCKER_RUN,
            image=PINNED_IMAGE,
            network="none",
            read_only_rootfs=True,
        ),
        state_dir=ctx.state_dir,
    )
    ar_sha = compute_research_policy_sha(backend="autoresearch", policy=ctx.config.research_policy)
    good_factory = build_research_backend_factory(
        ctx,
        verify_executor=qualified_replay,
        expected_policy_shas={"autoresearch": ar_sha},
    )
    assert isinstance(good_factory("autoresearch"), AutoresearchAdapter)
    assert isinstance(good_factory("openevolve"), OpenEvolveAdapter)
    assert isinstance(good_factory("shinkaevolve"), ShinkaEvolveAdapter)

    # Wrong expected_policy_sha fails closed!
    bad_sha_factory = build_research_backend_factory(
        ctx,
        verify_executor=qualified_replay,
        expected_policy_shas={"autoresearch": "0" * 64},
    )
    with pytest.raises(ResearchIsolationViolationError, match="policy_sha mismatch"):
        bad_sha_factory("autoresearch")

    # 3. ResearchLaneCoordinator also blocks unisolated replay BEFORE spawning search!
    spawn_marker = tmp_path / "must-not-spawn.txt"
    sentinel_exe = _write_exe(
        tmp_path / "sentinel.py",
        f"from pathlib import Path\nPath({str(spawn_marker)!r}).write_text('ran')\n",
    )
    # Build an engine where backend is isolated_container but verify_executor is HOST
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec = SpecContract(
        id="SPIKE-099",
        slug="replay-isolation-gate",
        title="Verify replay isolation gate runs before search",
        kind=SpecKind.SPIKE,
        status=SpecStatus.READY,
        target_branch="main",
        spec_review=True,
        spec_approved=True,
        allowed_paths=["app/model.py"],
        research=ResearchContract(
            version=1,
            question="Should never run search if replay executor lacks isolation",
            backend="autoresearch",
            policy_sha=ar_sha,
            budget=ResearchBudget(wall_seconds=60, trials=6, parallelism=1),
            task=OptimizationTask(
                mode="B",
                metric_name="val_bpb",
                unit="bpb",
                direction="minimize",
                min_effect=0.05,
                evaluation_plan_sha=DIGEST_A,
            ),
        ),
    )
    spec_store.save_spec(spec)
    state_dir = repo / ".forgecruise" / "state"
    with RuntimeStore(state_dir / "runtime.db") as store:
        host_exec = HostVerifyExecutor(VerifyExecutorConfig(mode=VerifyExecutorMode.HOST))
        sandbox = GitWorktreeSandbox(
            repo,
            protected_paths=[],
            worktrees_root=state_dir / "worktrees",
            state_dir=state_dir,
            verify_executor=host_exec,
        )
        engine = WorkflowEngine(
            repo_root=repo,
            config=ctx.config,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=MockRunner(),
            host=LocalGitAdapter(repo, store),
            project_id="factory-demo",
            research_paths=ResearchPathsContext(
                specs_root=spec_store.specs_root,
                state_dir=state_dir,
                experiments_docs_dir=ext_docs / "docs" / "experiments",
                adr_docs_dir=ext_docs / "docs" / "adr",
            ),
            verify_executor=host_exec,
        )
        run = engine.research_lane.execute_research_spec(spec)
        assert run.phase == RunPhase.NEEDS_HUMAN
        assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert not spawn_marker.exists()
        # Reservation was cleanly released because failure happened pre-spawn!
        allocator = ResearchBudgetAllocator(
            store, ctx.config.research_policy, project_id="factory-demo"
        )
        assert allocator.outstanding_usage()["wall_seconds"] == 0
        _ = sentinel_exe
