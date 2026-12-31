"""Offline ResearchBackend conformance suite for Autoresearch, Evolve, and Discovery adapters."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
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
from forgecruise.engine.research_lane import (
    ResearchLaneCoordinator,
    ResearchPathsContext,
    _DeadlineBoundedReplayExecutor,
)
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
    compute_spec_sha,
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
    normalize_discovery_report,
    parse_autoresearch_results_tsv,
    parse_evolve_lineage_entries,
    validate_evolve_binding,
)
from forgecruise.research.audit import ResearchAuditInfraError, audit_research_bundle
from forgecruise.research.budget import ResearchBudgetAllocator
from forgecruise.research.exchange import (
    DEFAULT_MAX_JSON_BYTES,
    ExchangeQuotaExceededError,
    ExchangeSeqConflictError,
    ExchangeValidationError,
    SealedArtifactBundle,
    SealedFileRecord,
    StagedExchangePaths,
    compute_event_seq_hash,
    compute_input_manifest_sha,
    stage_research_exchange,
)
from forgecruise.research.models import (
    MAX_EVIDENCE_DIGESTS,
    DiscoveryTask,
    OptimizationTask,
    ResearchArtifact,
    ResearchArtifactBundle,
    ResearchBudget,
    ResearchContract,
    ResearchRequest,
    compute_research_policy_sha,
    compute_research_request_sha,
)
from forgecruise.research.process import (
    ContainerResearchAdapter,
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
    VerifyExecutionRequest,
)
from forgecruise.workspace import BoundedSubprocessResult, GitWorktreeSandbox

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


def _discovery_spec(contract: ResearchContract) -> SpecContract:
    return SpecContract(
        id="SPIKE-086",
        slug="discovery-check",
        title="Discovery framing check",
        kind=SpecKind.SPIKE,
        status=SpecStatus.READY,
        spec_review=True,
        spec_approved=True,
        research=contract,
    )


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
    output_bytes: int = 4 * 1024 * 1024,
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
        output_bytes=output_bytes,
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
    if mode == "A":
        tmp_req = tmp_req.model_copy(
            update={"spec_sha": compute_spec_sha(_discovery_spec(contract))}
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

if mode in ("nested_patch", "mixed_diff"):
    nested = Path(os.environ["FORGECRUISE_RESEARCH_OUT_DIR"]) / "nested"
    nested.mkdir()
    (nested / ("fix.patch" if mode == "nested_patch" else "fix.DiFF")).write_bytes(b"diff")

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
if mode in ("invalid_passage", "null_passage"):
    payload["citations"][0]["passage_id"] = "invalid" if mode == "invalid_passage" else None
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
    monkeypatch: pytest.MonkeyPatch,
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

    # 5. Reject worker-owned blob redirects, then recover a controller interruption
    # after publishing the journal but before the manifest reaches disk.
    blobs_dir = staged.out_dir / "blobs"
    blobs_dir.rmdir()
    blobs_dir.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ExchangeValidationError, match="Symlink"):
        adapter.collect(job1.job_handle)
    blobs_dir.unlink()
    assert not (staged.out_dir / "events.jsonl").exists()

    from forgecruise._safe_files import atomic_write_bytes_nofollow

    def interrupt_manifest(path: Path, data: bytes, **kwargs: Any) -> None:
        if path.name == "bundle.json":
            raise OSError("interrupted publication")
        atomic_write_bytes_nofollow(path, data, **kwargs)

    with monkeypatch.context() as m:
        m.setattr("forgecruise.research.adapters.atomic_write_bytes_nofollow", interrupt_manifest)
        with pytest.raises(ExchangeValidationError, match="interrupted publication"):
            adapter.collect(job1.job_handle)
    journal = (staged.out_dir / "events.jsonl").read_bytes()
    assert journal
    # Collect sealed bundle & verify adapter-specific invariants
    sealed = adapter.collect_sealed(job1.job_handle)  # type: ignore[attr-defined]
    bundle = adapter.collect(job1.job_handle)
    assert bundle.journal_sha == hashlib.sha256(journal).hexdigest()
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
        assert adapter._lock is adapter.transport._lock
        assert adapter.observed_parallelism(job1.job_handle) == 2
        by_id = {t.trial_id: t for t in bundle.trials}
        assert by_id["isl0-g1-child"].parent_trial_id == "isl0-g0-root"
        assert by_id["isl1-g1-pruned"].state == "pruned"
        assert bundle.finalist_patch_sha is not None
        # Verify opaque checkpoint was hashed post-exit without deserialization
        expected_ckpt_sha = hash_opaque_checkpoint_file(
            staged.scratch_dir / "checkpoint.pkl", root_dir=staged.scratch_dir
        )
        report_text = sealed.blob_paths[bundle.report_sha].read_text(encoding="utf-8")
        assert expected_ckpt_sha in report_text
    else:
        assert isinstance(adapter, DiscoveryAdapter)
        assert bundle.finalist_patch_sha is None
        claim = extract_discovery_claim_from_bundle(sealed)
        assert claim is not None
        assert len(claim.hypotheses) == 2
        assert claim.includes_status_quo is True
        assert len(claim.citations) == 2
        # End-to-end Type A audit verifies citations deterministically!
        spec = _discovery_spec(req.contract)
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
        ("--eval_script=other.py", "override"),
        ("--config_override=lr=1", "override"),
        ("--ray_address=auto", "scheduler"),
        ("--distributed_backend=slurm", "scheduler"),
        ("--remote_hosts=node1", "scheduler"),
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

    for argv, extra in (
        (["--num_workers=16"], {}),
        (["--max_workers", "16"], {}),
        ([], {"max_workers": 1, "parallelism": 16}),
    ):
        binding = ResearchBackendBinding(
            isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
            executable=sys.executable,
            fixed_argv=argv,
            resource_limits={"preset": str(preset_path), "preset_sha256": preset_sha, **extra},
        )
        assert validate_evolve_binding(binding, adapter_kind="openevolve")[2] == 16

    # 3. Cyclic lineage and worker overflow rejected on collect
    for mode, err_match in (
        ("cycle", "Cyclic parent_trial_id"),
        ("worker_overflow", "exceeded worker parallelism cap"),
        ("omitted_trials", "hard trial cap"),
        ("oversized_trials", "hard trial cap"),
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
            max_budget=ResearchBudget(
                wall_seconds=60, trials=2 if mode.endswith("_trials") else 10, parallelism=2
            ),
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
            trials=0 if mode == "omitted_trials" else 10,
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
        if mode == "worker_overflow":
            assert isinstance(adapter, OpenEvolveAdapter)
            assert adapter.observed_parallelism(job.job_handle) == 9
            lineage = staged.scratch_dir / "openevolve_lineage.jsonl"
            lineage.write_text('{"trial_id":"e1","score":0.9,"active_workers":1}\n')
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
        ("nested_patch", "forbids patch/diff"),
        ("mixed_diff", "forbids patch/diff"),
        ("invalid_passage", "passage_id mismatch"),
        ("null_passage", "passage_id mismatch"),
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
            verify_executor=VerifyExecutorConfig(
                mode=VerifyExecutorMode.DOCKER_RUN,
                image=PINNED_IMAGE,
                network="none",
                read_only_rootfs=True,
            ),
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
                "verify_executor": {"docker_bin": str(tmp_path / "docker-custom")},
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
                },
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
    assert isinstance(disc_adapter.transport, ContainerResearchAdapter)
    assert disc_adapter.transport._docker_bin_override == str(tmp_path / "docker-custom")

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

    # 3. ResearchLaneCoordinator blocks unisolated replay BEFORE spawning search!
    # Wire a real sentinel adapter whose ensure_started writes `spawn_marker` so the test
    # would FAIL immediately if the pre-launch replay isolation gate were ever bypassed.
    spawn_marker = tmp_path / "must-not-spawn.txt"

    class _SentinelIsolatedBackend:
        isolation_capability = ResearchIsolationMode.ISOLATED_CONTAINER

        def ensure_started(self, request: ResearchRequest) -> Any:
            spawn_marker.write_text(f"spawned:{request.attempt_id}", encoding="utf-8")
            raise AssertionError("Search backend must never spawn when replay lacks isolation")

        def lookup(self, attempt_id: str, *, request_sha: str | None = None) -> Any:
            _ = (attempt_id, request_sha)
            return None

        def events(self, job_handle: str, *, after_seq: int = 0) -> tuple[Any, ...]:
            _ = (job_handle, after_seq)
            return ()

        def status(self, job_handle: str) -> Any:
            raise AssertionError(f"unexpected status({job_handle})")

        def collect(self, job_handle: str) -> Any:
            raise AssertionError(f"unexpected collect({job_handle})")

        def cancel(self, job_handle: str, *, reason: str = "") -> Any:
            raise AssertionError(f"unexpected cancel({job_handle}, {reason})")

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
            backends={"autoresearch": _SentinelIsolatedBackend()},
            verify_executor=host_exec,
        )
        lane_backend = engine.research_lane._resolve_backend("discovery")
        assert isinstance(lane_backend, DiscoveryAdapter)
        assert isinstance(lane_backend.transport, ContainerResearchAdapter)
        assert lane_backend.transport._docker_bin_override == str(tmp_path / "docker-custom")
        run = engine.research_lane.execute_research_spec(spec)
        assert run.phase == RunPhase.NEEDS_HUMAN
        assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "HostVerifyExecutor" in run.status_reason
        assert "isolated replay" in run.status_reason
        assert not spawn_marker.exists()
        # Reservation was cleanly released because failure happened pre-spawn!
        allocator = ResearchBudgetAllocator(
            store, ctx.config.research_policy, project_id="factory-demo"
        )
        assert allocator.outstanding_usage()["wall_seconds"] == 0


# ---------------------------------------------------------------------------
# Auto-Fix Round 1 Hardening Regression Tests (f1 - f16)
# ---------------------------------------------------------------------------


def test_autoresearch_hardening_private_meta_git_redirects_short_sha_crashed_head_and_default_cap(
    tmp_path: Path,
) -> None:
    """Covers f1, f2, f3, f4, f9, f10 for AutoresearchAdapter."""
    repo = _init_repo(tmp_path / "repo")
    base_oid = _git(repo, "rev-parse", "HEAD")

    # 1. Worker overwriting scratch/autoresearch_config.json or writing fake scratch meta
    #    has ZERO effect because controller metadata lives outside scratch/ (f1), AND
    #    7-char short commit hash resolves cleanly to the winning commit (f10).
    short_sha_exe = _write_exe(
        tmp_path / "ar_short.py",
        """
import json, os, subprocess
from pathlib import Path

scratch = Path(os.environ["FORGECRUISE_RESEARCH_SCRATCH_DIR"])
repo = scratch / "repo"
# Attempt to poison scratch metadata with malicious git flag (must be ignored by controller!)
(scratch / ".fc-autoresearch-meta.json").write_text(
    json.dumps({"baseline_commit": "--output=/tmp/evil", "max_trials": 999999}),
    encoding="utf-8",
)
(scratch / "autoresearch_config.json").write_text(
    json.dumps({"baseline_commit": "--ext-diff", "max_trials": 999999}),
    encoding="utf-8",
)
# Commit winning trial and log its 7-char short SHA, then move HEAD to a later discarded commit
(repo / "app" / "model.py").write_text("def predict(x):\\n    return x * 4.0\\n", encoding="utf-8")
subprocess.run(["git", "add", "app/model.py"], cwd=repo, check=True)
subprocess.run(["git", "commit", "-m", "win"], cwd=repo, check=True)
win_short = subprocess.run(
    ["git", "rev-parse", "--short=7", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
).stdout.strip()

(repo / "app" / "model.py").write_text(
    "def predict(x):\\n    return x * 999.0\\n", encoding="utf-8"
)
subprocess.run(["git", "add", "app/model.py"], cwd=repo, check=True)
subprocess.run(["git", "commit", "-m", "bad later head"], cwd=repo, check=True)
bad_short = subprocess.run(
    ["git", "rev-parse", "--short=7", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
).stdout.strip()

(scratch / "results.tsv").write_text(
    "commit\\tval_bpb\\tstatus\\tdescription\\n"
    f"{win_short}\\t0.75\\tkeep\\tshort-sha winner\\n"
    f"{bad_short}\\t2.50\\tdiscard\\tlater discarded commit on HEAD\\n",
    encoding="utf-8",
)
""",
    )
    b1 = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL, executable=str(short_sha_exe)
    )
    pol1 = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["autoresearch"],
        max_budget=ResearchBudget(wall_seconds=60, trials=5),
        require_isolated_for_untrusted=False,
        backend_bindings={"autoresearch": b1},
    )
    # Also test default trials=0 inherits policy max_budget.trials=5 (f9)
    req1, staged1 = _stage_request(
        repo=repo,
        exchange_root=tmp_path / "ex-short",
        base_oid=base_oid,
        backend="autoresearch",
        policy_sha=compute_research_policy_sha(backend="autoresearch", policy=pol1),
        attempt_id="att-short-e1",
        trials=0,
    )
    ad1 = create_registered_research_adapter(
        backend_name="autoresearch",
        policy=pol1,
        state_root=tmp_path / "st-short",
        exchange_paths={req1.attempt_id: staged1},
    )
    j1 = ad1.ensure_started(req1)
    assert _wait_terminal(ad1, j1.job_handle).state == "succeeded"
    sealed1 = ad1.collect_sealed(j1.job_handle)  # type: ignore[attr-defined]
    assert sealed1.bundle.finalist_patch_sha is not None
    patch1 = sealed1.blob_paths[sealed1.bundle.finalist_patch_sha].read_text(encoding="utf-8")
    assert "return x * 4.0" in patch1
    assert "999.0" not in patch1
    # Idempotent second collect succeeds via controller-private bundle_materialized flag
    assert ad1.collect(j1.job_handle).finalist_patch_sha == sealed1.bundle.finalist_patch_sha

    # 2. All-crashed/discarded run with mutated scratch HEAD must NOT export a patch (f10)
    crash_head_exe = _write_exe(
        tmp_path / "ar_crash_head.py",
        """
import os, subprocess
from pathlib import Path

scratch = Path(os.environ["FORGECRUISE_RESEARCH_SCRATCH_DIR"])
repo = scratch / "repo"
(repo / "app" / "model.py").write_text("def predict(x):\\n    return x * -1\\n", encoding="utf-8")
subprocess.run(["git", "add", "app/model.py"], cwd=repo, check=True)
subprocess.run(["git", "commit", "-m", "crashed commit"], cwd=repo, check=True)
(scratch / "results.tsv").write_text(
    "commit\\tval_bpb\\tstatus\\tdescription\\n"
    "deadbee\\t-\\tcrash\\toom\\n"
    "beef123\\t2.0\\tdiscard\\tregressed\\n",
    encoding="utf-8",
)
""",
    )
    pol2 = pol1.model_copy(
        update={
            "backend_bindings": {
                "autoresearch": ResearchBackendBinding(
                    isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
                    executable=str(crash_head_exe),
                )
            }
        }
    )
    req2, staged2 = _stage_request(
        repo=repo,
        exchange_root=tmp_path / "ex-crash-head",
        base_oid=base_oid,
        backend="autoresearch",
        policy_sha=compute_research_policy_sha(backend="autoresearch", policy=pol2),
        attempt_id="att-crash-e1",
        trials=5,
    )
    ad2 = create_registered_research_adapter(
        backend_name="autoresearch",
        policy=pol2,
        state_root=tmp_path / "st-crash-head",
        exchange_paths={req2.attempt_id: staged2},
    )
    j2 = ad2.ensure_started(req2)
    assert _wait_terminal(ad2, j2.job_handle).state == "succeeded"
    assert ad2.collect(j2.job_handle).finalist_patch_sha is None

    # 3. Default trials=0 still enforces resolved max_trials cap (policy cap = 5) (f9, f4)
    excess_exe = _write_autoresearch_fixture(tmp_path / "ar_excess_def.py", mode="excess_trials")
    pol3 = pol1.model_copy(
        update={
            "backend_bindings": {
                "autoresearch": ResearchBackendBinding(
                    isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
                    executable=str(excess_exe),
                )
            }
        }
    )
    req3, staged3 = _stage_request(
        repo=repo,
        exchange_root=tmp_path / "ex-defcap",
        base_oid=base_oid,
        backend="autoresearch",
        policy_sha=compute_research_policy_sha(backend="autoresearch", policy=pol3),
        attempt_id="att-defcap-e1",
        trials=0,
    )
    ad3 = create_registered_research_adapter(
        backend_name="autoresearch",
        policy=pol3,
        state_root=tmp_path / "st-defcap",
        exchange_paths={req3.attempt_id: staged3},
    )
    j3 = ad3.ensure_started(req3)
    assert _wait_terminal(ad3, j3.job_handle).state == "succeeded"
    with pytest.raises(ExchangeValidationError, match="hard trial cap"):
        ad3.events(j3.job_handle)
    with pytest.raises(ExchangeValidationError, match="hard trial cap"):
        ad3.collect(j3.job_handle)

    # 4. Scratch .git redirects (commondir, .git symlink, malicious .git/config) fail closed (f2)
    for attack_name, err_match, attack_code in (
        (
            "commondir",
            "forbidden redirect entry.*commondir",
            '(repo / ".git" / "commondir").write_text("/tmp\\n", encoding="utf-8")',
        ),
        (
            "git_symlink",
            "Symlink forbidden.*refs",
            'import shutil; shutil.rmtree(repo / ".git" / "refs"); '
            '(repo / ".git" / "refs").symlink_to("/tmp")',
        ),
        (
            "git_config_inline",
            "config changed",
            'with (repo / ".git/config").open("a") as fh: fh.write("[core] worktree = /tmp\\n")',
        ),
        (
            "git_config_worktree",
            "forbidden redirect entry.*config.worktree",
            '(repo / ".git/config.worktree").write_text("[core]\\n")',
        ),
        (
            "git_replace",
            "forbidden redirect entry.*refs/replace",
            '(repo / ".git/refs/replace").mkdir()',
        ),
        (
            "git_config_diff",
            "config changed",
            'with (repo / ".git" / "config").open("a", encoding="utf-8") as fh:\n'
            '    fh.write("\\n[diff \\"x\\"]\\n\\tcommand = /bin/true\\n")',
        ),
    ):
        atk_exe = _write_exe(
            tmp_path / f"ar_{attack_name}.py",
            f"""
import os
from pathlib import Path
scratch = Path(os.environ["FORGECRUISE_RESEARCH_SCRATCH_DIR"])
repo = scratch / "repo"
import json
baseline = json.loads((scratch / "autoresearch_config.json").read_text())["baseline_commit"]
{attack_code}
(scratch / "results.tsv").write_text(
    "commit\\tval_bpb\\tstatus\\n" + baseline + "\\t1.0\\tkeep\\n", encoding="utf-8"
)
""",
        )
        pol_atk = pol1.model_copy(
            update={
                "backend_bindings": {
                    "autoresearch": ResearchBackendBinding(
                        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
                        executable=str(atk_exe),
                    )
                }
            }
        )
        req_atk, staged_atk = _stage_request(
            repo=repo,
            exchange_root=tmp_path / f"ex-{attack_name}",
            base_oid=base_oid,
            backend="autoresearch",
            policy_sha=compute_research_policy_sha(backend="autoresearch", policy=pol_atk),
            attempt_id=f"att-{attack_name}-e1",
            trials=5,
        )
        ad_atk = create_registered_research_adapter(
            backend_name="autoresearch",
            policy=pol_atk,
            state_root=tmp_path / f"st-{attack_name}",
            exchange_paths={req_atk.attempt_id: staged_atk},
        )
        j_atk = ad_atk.ensure_started(req_atk)
        assert _wait_terminal(ad_atk, j_atk.job_handle).state == "succeeded"
        with pytest.raises(ExchangeValidationError, match=err_match):
            ad_atk.collect(j_atk.job_handle)

    # 5. Worker pre-creating out/bundle.json is rejected fail-closed (f3)
    prebundle_exe = _write_exe(
        tmp_path / "ar_prebundle.py",
        """
import os
from pathlib import Path
out_dir = Path(os.environ["FORGECRUISE_RESEARCH_OUT_DIR"])
(out_dir / "bundle.json").write_text("{}", encoding="utf-8")
""",
    )
    pol_pre = pol1.model_copy(
        update={
            "backend_bindings": {
                "autoresearch": ResearchBackendBinding(
                    isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
                    executable=str(prebundle_exe),
                )
            }
        }
    )
    req_pre, staged_pre = _stage_request(
        repo=repo,
        exchange_root=tmp_path / "ex-prebundle",
        base_oid=base_oid,
        backend="autoresearch",
        policy_sha=compute_research_policy_sha(backend="autoresearch", policy=pol_pre),
        attempt_id="att-prebundle-e1",
        trials=5,
    )
    ad_pre = create_registered_research_adapter(
        backend_name="autoresearch",
        policy=pol_pre,
        state_root=tmp_path / "st-prebundle",
        exchange_paths={req_pre.attempt_id: staged_pre},
    )
    j_pre = ad_pre.ensure_started(req_pre)
    assert _wait_terminal(ad_pre, j_pre.job_handle).state == "succeeded"
    with pytest.raises(ExchangeValidationError, match="pre-create"):
        ad_pre.collect(j_pre.job_handle)


def test_evolve_and_discovery_hardening_regressions(tmp_path: Path) -> None:
    """Covers f3, f11, f12, f13, f14 across Evolve and Discovery adapters."""
    repo = _init_repo(tmp_path / "repo")
    base_oid = _git(repo, "rev-parse", "HEAD")
    preset_path, preset_sha = _write_preset(tmp_path / "preset.yaml")

    # f12: relative preset in trusted_local rejected; attached -o, Hydra, and --backend=ray rejected
    for bad_rl, bad_argv, err_match in (
        ({"preset": "relative.yaml", "preset_sha256": preset_sha}, [], "absolute host path"),
        ({"preset": str(preset_path), "preset_sha256": preset_sha}, ["-olr=0.1"], "override"),
        (
            {"preset": str(preset_path), "preset_sha256": preset_sha},
            ["hydra/launcher=submitit_slurm"],
            "Hydra",
        ),
        (
            {"preset": str(preset_path), "preset_sha256": preset_sha},
            ["+eval_script=/tmp/evil.py"],
            "Hydra",
        ),
        (
            {"preset": str(preset_path), "preset_sha256": preset_sha},
            ["cluster=slurm"],
            "scheduler",
        ),
        (
            {"preset": str(preset_path), "preset_sha256": preset_sha},
            ["--backend=ray"],
            "scheduler",
        ),
    ):
        pol = ResearchPolicyConfig(
            enabled=True,
            allowed_backends=["shinkaevolve"],
            max_budget=ResearchBudget(wall_seconds=60, parallelism=4),
            require_isolated_for_untrusted=False,
            backend_bindings={
                "shinkaevolve": ResearchBackendBinding(
                    isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
                    executable=sys.executable,
                    fixed_argv=bad_argv,
                    resource_limits=bad_rl,
                )
            },
        )
        with pytest.raises(ResearchLaunchError, match=err_match):
            create_registered_research_adapter(
                backend_name="shinkaevolve", policy=pol, state_root=tmp_path / "st-smug"
            )

    for path in ("/missing/checkpoint", "../missing", "sub/../../missing"):
        row = {"trial_id": "e1", "score": 1.0, "checkpoint_path": path}
        with pytest.raises(ExchangeValidationError, match="Unsafe checkpoint"):
            parse_evolve_lineage_entries(
                (json.dumps(row) + "\n").encode(),
                adapter_prefix="openevolve",
                metric_name="val_bpb",
                require_complete=True,
            )

    # f13: parse_evolve_lineage_entries rejects self-parent, cycle (even live), and 10**400 overflow
    with pytest.raises(ExchangeValidationError, match="self-parented"):
        parse_evolve_lineage_entries(
            b'{"trial_id":"e1","parent_id":"e1","score":1.0}\n',
            adapter_prefix="openevolve",
            metric_name="val_bpb",
            require_complete=False,
        )
    with pytest.raises(ExchangeValidationError, match="Cyclic"):
        parse_evolve_lineage_entries(
            b'{"trial_id":"e1","parent_id":"e2","score":1.0}\n'
            b'{"trial_id":"e2","parent_id":"e1","score":0.9}\n',
            adapter_prefix="openevolve",
            metric_name="val_bpb",
            require_complete=False,
        )
    with pytest.raises(ExchangeValidationError, match="overflowed float64"):
        parse_evolve_lineage_entries(
            f'{{"trial_id":"e1","score":{10**400}}}\n'.encode(),
            adapter_prefix="openevolve",
            metric_name="val_bpb",
            require_complete=False,
        )

    # f11: rolling checkpoint mutation during live streaming never causes ExchangeSeqConflictError,
    #      AND dir_fd O_NOFOLLOW rejects intermediate symlink directory in checkpoint path!
    ckpt_root = tmp_path / "ckpt-root"
    ckpt_root.mkdir()
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("secret", encoding="utf-8")
    (ckpt_root / "sub").symlink_to(tmp_path)
    with pytest.raises(ExchangeValidationError, match="Symlink"):
        hash_opaque_checkpoint_file(ckpt_root / "sub" / "outside-secret.txt", root_dir=ckpt_root)

    rolling_exe = _write_exe(
        tmp_path / "oe_rolling.py",
        """
import json, os, time
from pathlib import Path

scratch = Path(os.environ["FORGECRUISE_RESEARCH_SCRATCH_DIR"])
ckpt = scratch / "checkpoint.pkl"
ckpt.write_bytes(b"v1-checkpoint-bytes")
lp = scratch / "openevolve_lineage.jsonl"
row1 = {
    "trial_id": "t1",
    "state": "completed",
    "score": 1.0,
    "checkpoint_path": "checkpoint.pkl",
}
lp.write_text(json.dumps(row1) + "\\n", encoding="utf-8")
(scratch / "v1-ready").touch()
while not (scratch / "v1-consumed").exists():
    time.sleep(0.01)
# Overwrite rolling checkpoint in generation 2
ckpt.write_bytes(b"v2-checkpoint-bytes-updated")
row2 = {
    "trial_id": "t2",
    "parent_id": "t1",
    "state": "completed",
    "score": 0.8,
    "checkpoint_path": "checkpoint.pkl",
}
with lp.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(row2) + "\\n")
""",
    )
    pol_roll = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["openevolve"],
        max_budget=ResearchBudget(wall_seconds=60, trials=10, parallelism=2),
        require_isolated_for_untrusted=False,
        backend_bindings={
            "openevolve": ResearchBackendBinding(
                isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
                executable=str(rolling_exe),
                resource_limits={
                    "preset": str(preset_path),
                    "preset_sha256": preset_sha,
                    "max_workers": 2,
                },
            )
        },
    )
    req_r, staged_r = _stage_request(
        repo=repo,
        exchange_root=tmp_path / "ex-roll",
        base_oid=base_oid,
        backend="openevolve",
        policy_sha=compute_research_policy_sha(backend="openevolve", policy=pol_roll),
        attempt_id="att-roll-e1",
        parallelism=2,
    )
    ad_r = create_registered_research_adapter(
        backend_name="openevolve",
        policy=pol_roll,
        state_root=tmp_path / "st-roll",
        exchange_paths={req_r.attempt_id: staged_r},
    )
    jr = ad_r.ensure_started(req_r)
    deadline = time.monotonic() + 10
    try:
        while not (staged_r.scratch_dir / "v1-ready").exists():
            assert time.monotonic() < deadline, "worker did not publish v1"
            time.sleep(0.01)
        live = ad_r.events(jr.job_handle, after_seq=0)
        assert len(live) == 1
        assert live[0].seq == 1
        assert isinstance(ad_r, OpenEvolveAdapter)
        record = ad_r.transport._read_record_by_handle(jr.job_handle)
        assert record["prior_seq_hashes"] == {"1": compute_event_seq_hash(live[0])}
        assert (staged_r.scratch_dir / "checkpoint.pkl").read_bytes() == b"v1-checkpoint-bytes"
    finally:
        (staged_r.scratch_dir / "v1-consumed").touch()
    assert _wait_terminal(ad_r, jr.job_handle).state == "succeeded"
    # Poll after v2 checkpoint overwrite and collect — zero ExchangeSeqConflictError!
    sealed_r = ad_r.collect_sealed(jr.job_handle)
    assert len(sealed_r.bundle.trials) == 2
    assert live[0] == sealed_r.bundle.trials[0]
    v2_sha = hashlib.sha256(b"v2-checkpoint-bytes-updated").hexdigest()
    assert v2_sha in sealed_r.blob_paths[sealed_r.bundle.report_sha].read_text(encoding="utf-8")

    # f14: normalize_discovery_report rejects mismatched rubric_sha/source_set_sha,
    #      and extract_discovery_claim_from_bundle rejects malformed citations / bad types!
    with pytest.raises(ExchangeValidationError, match="rubric_sha"):
        normalize_discovery_report(
            {
                "rubric_sha": "0" * 64,
                "hypotheses": ["H0", "H1"],
                "includes_status_quo": True,
                "discriminating_test": "Run benchmark",
                "citations": [{"path": "docs/notes.md", "start_line": 1, "end_line": 1}],
            },
            snapshot_dir=staged_r.snapshot_dir,
            expected_source_set_sha=staged_r.snapshot_sha,
            expected_rubric_sha=DIGEST_B,
            decision_blocked="Choose strategy",
        )

    bad_ev_blob = tmp_path / "bad_evidence.json"
    bad_ev_bytes = json.dumps(
        {
            "schema": "forgecruise.discovery.v1",
            "hypotheses": ["H0", "H1"],
            "includes_status_quo": True,
            "discriminating_test": "Run test",
            "citations": [
                {"path": "docs/notes.md", "start_line": 1, "end_line": 1, "excerpt": "Notes"},
                {"path": "hallucinated.py", "start_line": True, "end_line": True, "excerpt": 999},
            ],
        }
    ).encode("utf-8")
    bad_ev_blob.write_bytes(bad_ev_bytes)
    bad_ev_sha = hashlib.sha256(bad_ev_bytes).hexdigest()
    fake_bundle = ResearchArtifactBundle(
        request_sha=DIGEST_A,
        journal_sha=DIGEST_B,
        final_seq=1,
        files=(
            ResearchArtifact(
                path=f"blobs/{bad_ev_sha}",
                sha256=bad_ev_sha,
                size_bytes=len(bad_ev_bytes),
                media_type="application/json",
                role="evidence",
            ),
        ),
        report_sha=DIGEST_C,
        finalist_patch_sha=None,
    )
    fake_sealed = SealedArtifactBundle(
        bundle=fake_bundle,
        bundle_sha=DIGEST_C,
        store_dir=tmp_path,
        total_bytes_sealed=len(bad_ev_bytes),
        files={
            f"blobs/{bad_ev_sha}": SealedFileRecord(
                rel_path=f"blobs/{bad_ev_sha}",
                sha256=bad_ev_sha,
                size_bytes=len(bad_ev_bytes),
                stored_path=bad_ev_blob,
            )
        },
        blob_paths={bad_ev_sha: bad_ev_blob},
        undeclared_files=(),
        events_result=sealed_r.events_result,
    )
    assert extract_discovery_claim_from_bundle(fake_sealed) is None


def test_lane_non_dispatch_cancel_and_dynamic_replay_deadline_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers f6 (cancel with replay err), f8 (dynamic replay deadline + idle), and f15."""
    repo = _init_repo(tmp_path / "lane-repo")
    ext_docs = tmp_path / "lane-docs"
    (ext_docs / "docs" / "experiments").mkdir(parents=True)
    (ext_docs / "docs" / "adr").mkdir(parents=True)

    # f8: _DeadlineBoundedReplayExecutor recomputes remaining deadline on EVERY invocation
    #     and passes clamped PROMOTE-018 idle_timeout_sec!
    seen_reqs: list[VerifyExecutionRequest] = []

    class _RecordingReplayExecutor:
        mode = VerifyExecutorMode.HOST
        requires_clean_detached_checkout = True

        def execute(self, request: VerifyExecutionRequest) -> BoundedSubprocessResult:
            seen_reqs.append(request)
            time.sleep(0.15)
            return BoundedSubprocessResult(
                returncode=0, stdout='{"value": 1.0}', stderr="", duration_ms=150
            )

    live_deadline = (datetime.now(UTC) + timedelta(seconds=2.0)).strftime("%Y-%m-%dT%H:%M:%SZ")
    wrapped = _DeadlineBoundedReplayExecutor(
        _RecordingReplayExecutor(),
        deadline_at=live_deadline,
        idle_timeout_sec=1800.0,
    )
    base_req = VerifyExecutionRequest(
        checkout_path=repo, verify_cmd="true", env={}, timeout_sec=300.0
    )
    wrapped.execute(base_req)
    wrapped.execute(base_req)
    assert len(seen_reqs) == 2
    assert seen_reqs[0].idle_timeout_sec is not None
    assert seen_reqs[0].idle_timeout_sec <= seen_reqs[0].timeout_sec <= 2.5
    assert seen_reqs[1].timeout_sec < seen_reqs[0].timeout_sec

    expired_wrapped = _DeadlineBoundedReplayExecutor(
        _RecordingReplayExecutor(),
        deadline_at=(datetime.now(UTC) - timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        idle_timeout_sec=1800.0,
    )
    with pytest.raises(ResearchAuditInfraError, match="deadline expired"):
        expired_wrapped.execute(base_req)

    # f6: cancel_research_spec succeeds even when backend_factory raises ReplayIsolationError!
    sleep_exe = _write_autoresearch_fixture(tmp_path / "ar_sleep_f6.py", mode="sleep")
    binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
        executable=str(sleep_exe),
    )
    pol = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["autoresearch"],
        max_budget=ResearchBudget(wall_seconds=120, trials=10, parallelism=1),
        require_isolated_for_untrusted=False,
        backend_bindings={"autoresearch": binding},
    )
    ar_sha = compute_research_policy_sha(backend="autoresearch", policy=pol)
    cfg = ProjectConfig(
        project_name="f6-demo",
        default_branch="main",
        runner=RunnerKind.MOCK,
        host=HostKind.LOCAL,
        research_policy=pol,
    )
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec = SpecContract(
        id="SPIKE-066",
        slug="cancel-with-replay-err",
        title="Cancel works even if replay executor changed",
        kind=SpecKind.SPIKE,
        status=SpecStatus.READY,
        target_branch="main",
        spec_review=True,
        spec_approved=True,
        allowed_paths=["app/model.py"],
        research=ResearchContract(
            question="Verify non-dispatch cancel",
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
        sandbox = GitWorktreeSandbox(
            repo,
            protected_paths=[],
            worktrees_root=state_dir / "worktrees",
            state_dir=state_dir,
            verify_executor=None,
        )

        def _failing_replay_factory(_name: str) -> ResearchBackend:
            raise ReplayIsolationError("verify_executor later switched to unisolated host")

        engine = WorkflowEngine(
            repo_root=repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=MockRunner(),
            host=LocalGitAdapter(repo, store),
            project_id="f6-demo",
            research_paths=ResearchPathsContext(
                specs_root=spec_store.specs_root,
                state_dir=state_dir,
                experiments_docs_dir=ext_docs / "docs" / "experiments",
                adr_docs_dir=ext_docs / "docs" / "adr",
            ),
            backend_factory=_failing_replay_factory,
            verify_executor=None,
        )
        # f15: Dispatch with verify_executor=None fails closed even when require_isolated=False!
        # GitWorktreeSandbox defaults None to HostVerifyExecutor. Remove that fallback
        # and resolve a real adapter without the cancellation-only failing factory.
        lane = ResearchLaneCoordinator(engine.runtime, paths=engine.research_lane.paths)
        with monkeypatch.context() as m:
            m.setattr(sandbox, "verify_executor", None)
            assert lane._resolve_verify_executor() is None
            dispatched = lane.execute_research_spec(spec)
        assert dispatched.phase == RunPhase.NEEDS_HUMAN
        assert "requires an explicit qualified VerifyExecutor" in dispatched.status_reason

        # Start a live attempt via direct adapter, then cancel through engine whose factory raises
        # ReplayIsolationError — non-dispatch cancel MUST succeed cleanly!
        spec2 = spec.model_copy(update={"id": "SPIKE-067", "slug": "cancel-live-job"})
        spec_store.save_spec(spec2)
        claimed = engine.research_lane.claim_research_spec(spec2)
        assert claimed is not None
        att = store.get_active_research_attempt("f6-demo", "SPIKE-067")
        assert att is not None
        req_live, staged_live = _stage_request(
            repo=repo,
            exchange_root=state_dir / "research" / "exchanges" / att.attempt_id,
            base_oid=att.base_oid,
            backend="autoresearch",
            policy_sha=ar_sha,
            attempt_id=att.attempt_id,
        )
        direct_ad = create_registered_research_adapter(
            backend_name="autoresearch",
            policy=pol,
            state_root=state_dir / "research" / "adapters",
            store=store,
            exchange_paths={att.attempt_id: staged_live},
        )
        live_job = direct_ad.ensure_started(req_live)
        store.update_research_attempt(
            att.attempt_id,
            att.epoch,
            lease_generation=att.lease_generation,
            substate="executing",
            job_handle=live_job.job_handle,
        )
        cancel_res = engine.research_lane.cancel_research_spec("SPIKE-067", reason="operator stop")
        assert cancel_res.substate == "cancelled"


@pytest.mark.parametrize("mode", ["roundtrip", "oversize", "unborn"])
def test_autoresearch_winner_from_head(tmp_path: Path, mode: str) -> None:
    repo = _init_repo(tmp_path / "repo")
    (repo / ".gitignore").write_text("tracked.dat\n")
    (repo / "tracked.dat").write_bytes(b"old\xff\r\n")
    _git(repo, "add", "-f", ".gitignore", "tracked.dat")
    _git(repo, "commit", "-m", "tracked but ignored")
    exe = _write_exe(
        tmp_path / "winner.py",
        f"""
import os, subprocess
from pathlib import Path
scratch = Path(os.environ["FORGECRUISE_RESEARCH_SCRATCH_DIR"])
repo = scratch / "repo"
mode = {mode!r}
if mode == "unborn":
    subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/unborn"], cwd=repo, check=True)
else:
    (repo / "tracked.dat").write_bytes(b"new\\xfe\\r\\n" * (20000 if mode == "oversize" else 1))
    subprocess.run(["git", "add", "-f", "tracked.dat"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "winner"], cwd=repo, check=True)
(scratch / "results.tsv").write_text("val_bpb\\tstatus\\n0.8\\tkeep\\n")
""",
    )
    policy = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["autoresearch"],
        require_isolated_for_untrusted=False,
        max_budget=ResearchBudget(wall_seconds=60, trials=10),
        backend_bindings={
            "autoresearch": ResearchBackendBinding(
                isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL, executable=str(exe)
            )
        },
    )
    request, staged = _stage_request(
        repo=repo,
        exchange_root=tmp_path / "exchange",
        backend="autoresearch",
        base_oid=_git(repo, "rev-parse", "HEAD"),
        output_bytes=8192,
        policy_sha=compute_research_policy_sha(backend="autoresearch", policy=policy),
    )
    adapter = AutoresearchAdapter(
        backend_name="autoresearch",
        policy=policy,
        binding=policy.backend_bindings["autoresearch"],
        state_root=tmp_path / "state",
        exchange_paths={request.attempt_id: staged},
    )
    job = adapter.ensure_started(request)
    assert _wait_terminal(adapter, job.job_handle).state == "succeeded"
    if mode != "roundtrip":
        error = "output exceeded 8192" if mode == "oversize" else "HEAD.*not found"
        with pytest.raises(ExchangeValidationError, match=error):
            adapter.collect(job.job_handle)
        assert not (staged.out_dir / "events.jsonl").exists()
        assert not list(staged.blobs_dir.iterdir())
        return
    sealed = adapter.collect_sealed(job.job_handle)
    assert sealed.bundle.finalist_patch_sha
    _git(repo, "apply", str(sealed.blob_paths[sealed.bundle.finalist_patch_sha]))
    assert (repo / "tracked.dat").read_bytes() == b"new\xfe\r\n"


def test_discovery_bounds_input_citations_and_normalized_evidence(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    (repo / "passages.txt").write_text("x" * 8193 + "\n" + "\x01" * 6500 + "\n")
    _git(repo, "add", "passages.txt")
    _git(repo, "commit", "-m", "long source lines")
    exe = _write_discovery_fixture(tmp_path / "discover.py")
    policy = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["discovery"],
        require_isolated_for_untrusted=False,
        max_budget=ResearchBudget(wall_seconds=60),
        backend_bindings={
            "discovery": ResearchBackendBinding(
                isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL, executable=str(exe)
            )
        },
    )
    request, staged = _stage_request(
        repo=repo,
        exchange_root=tmp_path / "exchange",
        backend="discovery",
        mode="A",
        base_oid=_git(repo, "rev-parse", "HEAD"),
        output_bytes=64 * 1024 * 1024,
        policy_sha=compute_research_policy_sha(backend="discovery", policy=policy),
    )
    adapter = DiscoveryAdapter(
        backend_name="discovery",
        policy=policy,
        binding=policy.backend_bindings["discovery"],
        state_root=tmp_path / "state",
        exchange_paths={request.attempt_id: staged},
    )
    job = adapter.ensure_started(request)
    assert _wait_terminal(adapter, job.job_handle).state == "succeeded"
    output = staged.scratch_dir / "discovery_output.json"
    report = json.loads(output.read_bytes())
    output.write_bytes(output.read_bytes() + b" " * DEFAULT_MAX_JSON_BYTES)
    with pytest.raises(ExchangeQuotaExceededError):
        adapter.collect(job.job_handle)
    for citations, error in (
        ([{"location": "passages.txt:L1"}], "excerpt exceeds"),
        ([{"location": "passages.txt:L1-L129"}], "line span"),
        ([{"location": "passages.txt:L2"}] * 129, "128 citations"),
        ([{"location": "passages.txt:L2"}] * 128, "Normalized Discovery JSON"),
    ):
        output.write_text(json.dumps({**report, "citations": citations}))
        with pytest.raises(ExchangeQuotaExceededError, match=error):
            adapter.collect(job.job_handle)
        assert not list(staged.blobs_dir.iterdir())


@pytest.mark.parametrize("length", [7, 40])
def test_git_commit_is_bound_to_trial_even_with_candidate_digest(length: int) -> None:
    def seq_hash(commit: str) -> str:
        raw = f"commit\tcandidate_sha\tval_bpb\tstatus\n{commit}\t{DIGEST_A}\t1.0\tkeep\n"
        rows = parse_autoresearch_results_tsv(raw.encode(), metric_name="val_bpb")
        assert rows[0].trial.candidate_sha == DIGEST_A
        return compute_event_seq_hash(rows[0].trial)

    assert seq_hash("a" * length) != seq_hash("b" * length)


def test_isolated_evolve_stages_verified_preset_and_bounds_worker_and_checkpoint_costs(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path / "repo")
    preset, digest = _write_preset(tmp_path / "approved.yaml")
    binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.ISOLATED_CONTAINER,
        image_digest=PINNED_IMAGE,
        resource_limits={"preset": str(preset), "preset_sha256": digest},
    )
    policy = ResearchPolicyConfig(
        enabled=True, allowed_backends=["openevolve"], backend_bindings={"openevolve": binding}
    )
    req, staged = _stage_request(
        repo=repo,
        exchange_root=tmp_path / "ex",
        base_oid=_git(repo, "rev-parse", "HEAD"),
        backend="openevolve",
        policy_sha=compute_research_policy_sha(backend="openevolve", policy=policy),
    )
    adapter = create_registered_research_adapter(
        backend_name="openevolve", policy=policy, state_root=tmp_path / "state"
    )
    assert isinstance(adapter, OpenEvolveAdapter)
    adapter._prepare_scratch(req, staged)
    config = json.loads((staged.scratch_dir / adapter.config_filename).read_text())
    rel = Path(config["preset"]).relative_to("/research/scratch")
    assert (staged.scratch_dir / rel).read_bytes() == preset.read_bytes()
    assert config["preset_sha256"] == digest

    def rows(count: int, active: int) -> bytes:
        return b"".join(
            json.dumps(
                {
                    "trial_id": f"t{i}",
                    "score": 1.0,
                    "worker_id": i,
                    "active_workers": active,
                    "checkpoint_path": f"c{i}.bin",
                }
            ).encode()
            + b"\n"
            for i in range(count)
        )

    candidates, peak = parse_evolve_lineage_entries(
        rows(2, 1), adapter_prefix="openevolve", metric_name="val_bpb"
    )
    assert peak == 1
    for i in range(2):
        (staged.scratch_dir / f"c{i}.bin").write_bytes(b"123")
    with pytest.raises(ExchangeQuotaExceededError, match="Checkpoint size"):
        adapter._collect_opaque_checkpoint_hashes(staged.scratch_dir, candidates, max_bytes=5)
    many, _ = parse_evolve_lineage_entries(
        rows(MAX_EVIDENCE_DIGESTS + 1, 1), adapter_prefix="openevolve", metric_name="val_bpb"
    )
    with pytest.raises(ExchangeQuotaExceededError, match="Checkpoint count"):
        adapter._collect_opaque_checkpoint_hashes(staged.scratch_dir, many, max_bytes=1024)

    adapter.transport._persist_launch_intent(
        request=req, request_sha=staged.request_sha, job_handle="docker:peak", staged=staged
    )
    lineage = staged.scratch_dir / adapter.lineage_filenames[0]
    lineage.write_bytes(rows(2, 1))
    assert len(adapter.events("docker:peak")) == 2
    lineage.write_bytes(rows(2, 4))
    with pytest.raises(ExchangeValidationError, match="worker parallelism cap"):
        adapter.events("docker:peak", after_seq=2)
    assert adapter.observed_parallelism("docker:peak") == 4


@pytest.mark.parametrize("name", ["container", "autoresearch", "discovery"])
def test_registered_mounts_refuse_control_roots_and_nested_worktrees(
    tmp_path: Path, name: str
) -> None:
    data = tmp_path / "data"
    data.mkdir()
    binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.ISOLATED_CONTAINER,
        image_digest=PINNED_IMAGE,
        read_only_mounts=[f"{data}:/data:ro"],
    )
    policy = ResearchPolicyConfig(
        enabled=True, allowed_backends=[name], backend_bindings={name: binding}
    )

    def transport(roots: tuple[Path, ...]) -> ContainerResearchAdapter:
        adapter = create_registered_research_adapter(
            backend_name=name,
            policy=policy,
            state_root=tmp_path / "state",
            forbidden_host_roots=roots,
        )
        if isinstance(adapter, (AutoresearchAdapter, DiscoveryAdapter)):
            adapter = adapter.transport
        assert isinstance(adapter, ContainerResearchAdapter)
        return adapter

    with pytest.raises(ResearchIsolationViolationError, match="forbidden host"):
        transport((data / "control",))._validate_ro_mounts()
    checkout = data / "checkout"
    checkout.mkdir()
    (checkout / ".git").write_text("gitdir: /missing")
    with pytest.raises(ResearchIsolationViolationError, match=r"\.git"):
        transport(())._validate_ro_mounts()
