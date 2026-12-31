"""Unit tests for FEAT-084: bounded filesystem exchange and isolation-qualified runners."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from forgecruise.config import (
    ResearchBackendBinding,
    ResearchIsolationMode,
    ResearchPolicyConfig,
    SubmoduleMode,
)
from forgecruise.ports import ResearchBackend, ResearchLookupUncertainError
from forgecruise.research.exchange import (
    ExchangeError,
    ExchangeQuotaExceededError,
    ExchangeSeqConflictError,
    ExchangeValidationError,
    cleanup_staged_exchange,
    compute_event_seq_hash,
    compute_input_manifest_sha,
    compute_tree_manifest_sha,
    parse_untrusted_json_bytes,
    parse_untrusted_json_file,
    read_events_jsonl,
    seal_artifact_bundle,
    stage_research_exchange,
)
from forgecruise.research.models import (
    DiscoveryTask,
    ExperimentTrial,
    OptimizationTask,
    ResearchArtifact,
    ResearchArtifactBundle,
    ResearchBudget,
    ResearchContract,
    ResearchProgress,
    ResearchRequest,
    canonical_json_bytes,
    compute_research_request_sha,
)
from forgecruise.research.process import (
    ContainerResearchAdapter,
    LocalProcessResearchAdapter,
    ResearchBackendError,
    ResearchCancelError,
    ResearchIsolationViolationError,
    ResearchLaunchError,
    create_research_adapter,
)
from forgecruise.workspace import BoundedSubprocessResult

DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
DIGEST_C = "c" * 64
PINNED_IMAGE = f"ghcr.io/example/research-sandbox@sha256:{'d' * 64}"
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


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("def score(x):\n    return x + 1\n", encoding="utf-8")
    (repo / ".env.example").write_text("MODE=dev\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD")


def _make_request(
    base_oid: str,
    *,
    attempt_id: str = "att-run-001-e1",
    epoch: int = 1,
    trials: int = 0,
    wall_seconds: int = 60,
    output_bytes: int = 1024 * 1024,
    mode: str = "B",
    input_manifest_sha: str = DIGEST_C,
) -> ResearchRequest:
    task: Any
    if mode == "A":
        task = DiscoveryTask(
            decision_blocked="Choose parser architecture",
            source_set_sha=DIGEST_A,
            rubric_sha=DIGEST_B,
        )
    else:
        task = OptimizationTask(
            metric_name="accuracy",
            unit="ratio",
            direction="maximize",
            min_effect=0.05,
            evaluation_plan_sha=DIGEST_A,
        )
    budget = ResearchBudget(wall_seconds=wall_seconds, output_bytes=output_bytes, trials=trials)
    contract = ResearchContract(
        question="Improve accuracy cleanly",
        backend="sandbox-runner",
        policy_sha=DIGEST_B,
        budget=budget,
        task=task,
    )
    return ResearchRequest(
        project_id="demo",
        spec_id="SPIKE-001",
        run_id="run-001",
        attempt_id=attempt_id,
        epoch=epoch,
        spec_sha=DIGEST_A,
        base_oid=base_oid,
        input_manifest_sha=input_manifest_sha,
        effective_budget=budget,
        contract=contract,
    )


def _write_valid_out_dir(
    out_dir: Path,
    *,
    request_sha: str,
    report_text: str = "# Research Report\nClean evidence.\n",
    patch_text: str | None = None,
    trials: list[ExperimentTrial] | None = None,
    extra_events: list[ResearchProgress | ExperimentTrial] | None = None,
    extra_files: dict[str, bytes] | None = None,
) -> tuple[ResearchArtifactBundle, dict[int, str]]:
    blobs = out_dir / "blobs"
    blobs.mkdir(parents=True, exist_ok=True)
    report_bytes = report_text.encode("utf-8")
    report_path = blobs / "report.md"
    report_path.write_bytes(report_bytes)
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

    finalist_patch_sha: str | None = None
    if patch_text is not None:
        patch_bytes = patch_text.encode("utf-8")
        patch_path = blobs / "finalist.patch"
        patch_path.write_bytes(patch_bytes)
        finalist_patch_sha = hashlib.sha256(patch_bytes).hexdigest()
        artifacts.append(
            ResearchArtifact(
                path="blobs/finalist.patch",
                sha256=finalist_patch_sha,
                size_bytes=len(patch_bytes),
                media_type="text/x-diff",
                role="patch",
            )
        )

    trial_list = (
        trials
        if trials is not None
        else [
            ExperimentTrial(
                trial_id="t-1",
                seq=1,
                state="completed",
                claimed_score=0.91,
                scenario_ids=("s1",),
            )
        ]
    )
    events_to_write: list[ResearchProgress | ExperimentTrial] = (
        list(extra_events) if extra_events is not None else list(trial_list)
    )
    seq_hashes: dict[int, str] = {}
    lines: list[bytes] = []
    for ev in events_to_write:
        seq_hashes[ev.seq] = compute_event_seq_hash(ev)
        lines.append(canonical_json_bytes(ev) + b"\n")
    events_bytes = b"".join(lines)
    (out_dir / "events.jsonl").write_bytes(events_bytes)
    journal_sha = hashlib.sha256(events_bytes).hexdigest()
    final_seq = max(seq_hashes.keys(), default=0)

    bundle = ResearchArtifactBundle(
        request_sha=request_sha,
        journal_sha=journal_sha,
        final_seq=final_seq,
        files=tuple(artifacts),
        trials=tuple(trial_list),
        report_sha=report_sha,
        finalist_patch_sha=finalist_patch_sha,
    )
    (out_dir / "bundle.json").write_bytes(canonical_json_bytes(bundle))

    if extra_files:
        for rel, data in extra_files.items():
            dest = out_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)

    return bundle, seq_hashes


def _is_pid_dead_or_zombie(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        raw = stat_path.read_text(encoding="utf-8", errors="ignore")
        rparen = raw.rfind(")")
        if rparen != -1:
            fields = raw[rparen + 1 :].strip().split()
            if fields and fields[0] == "Z":
                return True
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


# ----------------------------------------------------------------------
# 1. Strict Untrusted JSON Parser & Staging Tests
# ----------------------------------------------------------------------


def test_parse_untrusted_json_rejects_duplicates_nan_inf_depth_and_cap(tmp_path: Path) -> None:
    with pytest.raises(ExchangeValidationError, match="Duplicate JSON object key"):
        parse_untrusted_json_bytes(b'{"a": 1, "a": 2}')

    for bad in (b'{"v": NaN}', b'{"v": Infinity}', b'{"v": -Infinity}'):
        with pytest.raises(ExchangeValidationError, match="Non-finite JSON constant"):
            parse_untrusted_json_bytes(bad)

    deep_ok = ("[" * 16 + "1" + "]" * 16).encode("utf-8")
    assert parse_untrusted_json_bytes(deep_ok, max_depth=16) is not None

    deep_bad = ("[" * 17 + "1" + "]" * 17).encode("utf-8")
    with pytest.raises(ExchangeValidationError, match="nesting depth"):
        parse_untrusted_json_bytes(deep_bad, max_depth=16)

    oversized = tmp_path / "big.json"
    oversized.write_bytes(b'{"x": "' + (b"a" * 512) + b'"}')
    with pytest.raises(ExchangeQuotaExceededError, match="exceeds max_bytes"):
        parse_untrusted_json_file(oversized, max_bytes=128)


def test_stage_research_exchange_readonly_in_no_git_and_rejects_holdout_labels(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    base_oid = _init_repo(repo)
    req = _make_request(base_oid)

    # Holdout labels in public_plan must be rejected fail-closed.
    with pytest.raises(ExchangeValidationError, match="holdout_labels"):
        stage_research_exchange(
            tmp_path / "ex-bad",
            request=req,
            repo_root=repo,
            program_md="# Program\n",
            public_plan={"scenarios": ["s1"], "holdout_labels": {"q1": "yes"}},
        )

    staged = stage_research_exchange(
        tmp_path / "ex-ok",
        request=req,
        repo_root=repo,
        program_md="# Program\nOptimize score.\n",
        public_plan={"scenarios": ["s1"], "holdout_commitment_sha": DIGEST_A},
    )
    try:
        assert staged.request_sha == compute_research_request_sha(req)
        assert not (staged.snapshot_dir / ".git").exists()
        assert (staged.snapshot_dir / "src" / "app.py").is_file()
        assert (staged.snapshot_dir / ".env.example").is_file()
        assert stat.S_IMODE(staged.in_dir.stat().st_mode) == 0o555
        assert stat.S_IMODE(staged.request_path.stat().st_mode) == 0o444
        assert (
            compute_input_manifest_sha(
                snapshot_sha=compute_tree_manifest_sha(staged.snapshot_dir),
                program_md="# Program\nOptimize score.\n",
                public_plan={"scenarios": ["s1"], "holdout_commitment_sha": DIGEST_A},
            )
            == staged.input_manifest_sha
        )
    finally:
        cleanup_staged_exchange(staged.root)


def test_stage_research_exchange_fails_closed_on_unresolvable_submodule_gitlink(
    tmp_path: Path,
) -> None:
    sub_repo = tmp_path / "sub"
    sub_oid = _init_repo(sub_repo)
    parent_repo = tmp_path / "parent"
    _init_repo(parent_repo)
    # Record a 160000 gitlink commit entry directly in the index without needing network fetch.
    _git(
        parent_repo,
        "update-index",
        "--add",
        "--cacheinfo",
        f"160000,{sub_oid},libs/vendor",
    )
    _git(parent_repo, "commit", "-m", "add gitlink")
    base_oid = _git(parent_repo, "rev-parse", "HEAD")
    req = _make_request(base_oid)

    with pytest.raises(ExchangeError, match="unresolvable submodule gitlink"):
        stage_research_exchange(
            tmp_path / "ex-missing-mirror",
            request=req,
            repo_root=parent_repo,
            program_md="# Program\n",
            public_plan={"scenarios": ["s1"]},
        )

    staged = stage_research_exchange(
        tmp_path / "ex-with-mirror",
        request=req,
        repo_root=parent_repo,
        program_md="# Program\n",
        public_plan={"scenarios": ["s1"]},
        submodules=SubmoduleMode.INIT,
        submodule_mirrors={"libs/vendor": str(sub_repo)},
    )
    try:
        assert (staged.snapshot_dir / "libs" / "vendor" / "src" / "app.py").is_file()
        assert not (staged.snapshot_dir / "libs" / "vendor" / ".git").exists()
    finally:
        cleanup_staged_exchange(staged.root)


# ----------------------------------------------------------------------
# 2. Per-Sequence Hashed `events.jsonl` & Streaming Sealing Tests
# ----------------------------------------------------------------------


def test_read_events_jsonl_historical_seq_conflict_dedup_partial_and_gaps(tmp_path: Path) -> None:
    events_path = tmp_path / "events.jsonl"
    t1 = ExperimentTrial(trial_id="t-1", seq=1, state="completed", claimed_score=0.5)
    t2 = ExperimentTrial(trial_id="t-2", seq=2, state="completed", claimed_score=0.7)
    t1_hash = compute_event_seq_hash(t1)
    t2_hash = compute_event_seq_hash(t2)

    # Identical duplicate seq=1 + complete seq=2 + partial trailing line (ignored when streaming).
    raw = (
        canonical_json_bytes(t1)
        + b"\n"
        + canonical_json_bytes(t1)
        + b"\n"
        + canonical_json_bytes(t2)
        + b"\n"
        + b'{"trial_id": "t-3", "seq": 3'
    )
    events_path.write_bytes(raw)

    res = read_events_jsonl(events_path, after_seq=1, prior_seq_hashes={1: t1_hash})
    assert [e.seq for e in res.events] == [2]
    assert res.seq_hashes == {1: t1_hash, 2: t2_hash}
    assert res.has_partial_tail is True
    assert res.missing_seqs == ()

    with pytest.raises(ExchangeValidationError, match="incomplete"):
        read_events_jsonl(events_path, after_seq=0, require_complete=True)

    # Historical conflicting replay BEFORE `after_seq` must raise ExchangeSeqConflictError.
    t1_tampered = ExperimentTrial(trial_id="t-1", seq=1, state="completed", claimed_score=0.99)
    events_path.write_bytes(
        canonical_json_bytes(t1_tampered) + b"\n" + canonical_json_bytes(t2) + b"\n"
    )
    with pytest.raises(ExchangeSeqConflictError, match="Historical replay conflict at seq=1"):
        read_events_jsonl(events_path, after_seq=1, prior_seq_hashes={1: t1_hash})

    # Sequence gap reconciliation before bundle acceptance.
    t4 = ExperimentTrial(trial_id="t-4", seq=4, state="completed", claimed_score=0.8)
    events_path.write_bytes(canonical_json_bytes(t1) + b"\n" + canonical_json_bytes(t4) + b"\n")
    gap_res = read_events_jsonl(events_path, after_seq=0, require_no_gaps=False)
    assert gap_res.missing_seqs == (2, 3)
    with pytest.raises(ExchangeValidationError, match="missing sequence gap"):
        read_events_jsonl(events_path, after_seq=0, require_no_gaps=True)


def test_seal_artifact_bundle_enforces_preallocation_byte_cap_including_logs_and_undeclared(
    tmp_path: Path,
) -> None:
    req = _make_request("1" * 40)
    req_sha = compute_research_request_sha(req)
    out_dir = tmp_path / "out"
    _write_valid_out_dir(
        out_dir,
        request_sha=req_sha,
        extra_files={
            "logs/runner.log": b"L" * 4096,
            "undeclared_dump.bin": b"U" * 4096,
        },
    )

    # Budget smaller than total (declared + logs + undeclared) must fail pre-allocation check.
    with pytest.raises(ExchangeQuotaExceededError, match="budget exceeded"):
        seal_artifact_bundle(
            out_dir,
            tmp_path / "store-small",
            expected_request_sha=req_sha,
            max_output_bytes=4096,
        )

    sealed = seal_artifact_bundle(
        out_dir,
        tmp_path / "store-ok",
        expected_request_sha=req_sha,
        max_output_bytes=64 * 1024,
    )
    assert sealed.bundle.request_sha == req_sha
    assert "logs/runner.log" in sealed.undeclared_files
    assert "undeclared_dump.bin" in sealed.undeclared_files
    assert sealed.total_bytes_sealed > 8192
    assert (sealed.store_dir / "sealed_bundle.json").is_file()


def test_seal_artifact_bundle_rejects_symlink_hardlink_fifo_archive_and_cyclic_lineage(
    tmp_path: Path,
) -> None:
    req = _make_request("1" * 40)
    req_sha = compute_research_request_sha(req)

    # 1. Symlink inside out/
    out_sym = tmp_path / "out-sym"
    _write_valid_out_dir(out_sym, request_sha=req_sha)
    secret = tmp_path / "host-secret.txt"
    secret.write_text("TOP_SECRET", encoding="utf-8")
    os.symlink(secret, out_sym / "blobs" / "leak.txt")
    with pytest.raises(ExchangeValidationError, match="Symlink forbidden"):
        seal_artifact_bundle(
            out_sym, tmp_path / "st-sym", expected_request_sha=req_sha, max_output_bytes=10**6
        )

    # 2. Hardlink (st_nlink > 1) inside out/
    out_hl = tmp_path / "out-hl"
    _write_valid_out_dir(out_hl, request_sha=req_sha)
    os.link(secret, out_hl / "blobs" / "hardlinked.txt")
    with pytest.raises(ExchangeValidationError, match="Hardlinked file"):
        seal_artifact_bundle(
            out_hl, tmp_path / "st-hl", expected_request_sha=req_sha, max_output_bytes=10**6
        )

    # 3. FIFO inside out/
    out_fifo = tmp_path / "out-fifo"
    _write_valid_out_dir(out_fifo, request_sha=req_sha)
    os.mkfifo(out_fifo / "pipe.fifo")
    with pytest.raises(ExchangeValidationError, match="Non-regular file"):
        seal_artifact_bundle(
            out_fifo, tmp_path / "st-fifo", expected_request_sha=req_sha, max_output_bytes=10**6
        )

    # 4. Disguised ZIP archive (magic header without .zip extension)
    out_arc = tmp_path / "out-arc"
    _write_valid_out_dir(
        out_arc,
        request_sha=req_sha,
        extra_files={"blobs/smuggled.dat": b"PK\x03\x04fake-zip-payload"},
    )
    with pytest.raises(ExchangeValidationError, match="archive magic header"):
        seal_artifact_bundle(
            out_arc, tmp_path / "st-arc", expected_request_sha=req_sha, max_output_bytes=10**6
        )

    # 5. Cyclic trial parent_trial_id lineage
    out_cyc = tmp_path / "out-cyc"
    t1 = ExperimentTrial(trial_id="t-1", parent_trial_id="t-2", seq=1, state="completed")
    t2 = ExperimentTrial(trial_id="t-2", parent_trial_id="t-1", seq=2, state="completed")
    _write_valid_out_dir(out_cyc, request_sha=req_sha, trials=[t1, t2])
    with pytest.raises(ExchangeValidationError, match="Cyclic parent_trial_id"):
        seal_artifact_bundle(
            out_cyc, tmp_path / "st-cyc", expected_request_sha=req_sha, max_output_bytes=10**6
        )

    # 6. Type A forbids finalist_patch_sha
    out_type_a = tmp_path / "out-type-a"
    _write_valid_out_dir(
        out_type_a,
        request_sha=req_sha,
        patch_text="diff --git a/x b/x\n",
    )
    with pytest.raises(ExchangeValidationError, match="Type A"):
        seal_artifact_bundle(
            out_type_a,
            tmp_path / "st-a",
            expected_request_sha=req_sha,
            max_output_bytes=10**6,
            task_mode="A",
        )


# ----------------------------------------------------------------------
# 3. Honest Isolation Qualification, Crash Recovery, & Subreaper Tests
# ----------------------------------------------------------------------


def test_trusted_local_refused_fail_closed_when_isolation_required(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base_oid = _init_repo(repo)
    req = _make_request(base_oid)

    script = tmp_path / "noop.sh"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)

    binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
        executable=str(script),
    )
    policy = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["sandbox-runner"],
        require_isolated_for_untrusted=True,
        backend_bindings={"sandbox-runner": binding},
    )

    with pytest.raises(ResearchIsolationViolationError, match="trusted_local"):
        create_research_adapter(
            backend_name="sandbox-runner",
            policy=policy,
            state_root=tmp_path / "state",
            executes_untrusted_code=True,
        )

    adapter = LocalProcessResearchAdapter(
        backend_name="sandbox-runner",
        binding=binding,
        policy=policy,
        state_root=tmp_path / "state2",
        executes_untrusted_code=True,
    )
    assert isinstance(adapter, ResearchBackend)
    assert adapter.isolation_capability == ResearchIsolationMode.TRUSTED_LOCAL
    with pytest.raises(ResearchIsolationViolationError, match="require_isolated_for_untrusted"):
        adapter.ensure_started(req)


def test_local_adapter_launch_intent_before_spawn_crash_recovery_and_uncertain_lookup(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    base_oid = _init_repo(repo)
    req = _make_request(base_oid)
    req_sha = compute_research_request_sha(req)

    script = tmp_path / "runner.sh"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)

    staged = stage_research_exchange(
        tmp_path / "ex",
        request=req,
        repo_root=repo,
        program_md="# Program\n",
        public_plan={"scenarios": ["s1"]},
    )
    binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
        executable=str(script),
    )
    policy = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["sandbox-runner"],
        require_isolated_for_untrusted=False,
        backend_bindings={"sandbox-runner": binding},
    )
    state_root = tmp_path / "state"

    def _simulate_crash(_job: Any) -> None:
        raise RuntimeError("simulated power loss after launch intent persisted")

    adapter = LocalProcessResearchAdapter(
        backend_name="sandbox-runner",
        binding=binding,
        policy=policy,
        state_root=state_root,
        exchange_paths={req.attempt_id: staged},
        on_launch_intent_persisted=_simulate_crash,
    )

    # Confirmed absence returns None before launch.
    assert adapter.lookup(req.attempt_id) is None

    with pytest.raises(RuntimeError, match="simulated power loss"):
        adapter.ensure_started(req)

    # Fresh adapter instance recovers persisted launching intent instead of returning None!
    recovered = LocalProcessResearchAdapter(
        backend_name="sandbox-runner",
        binding=binding,
        policy=policy,
        state_root=state_root,
        exchange_paths={req.attempt_id: staged},
    )
    found = recovered.lookup(req.attempt_id, request_sha=req_sha, epoch=req.epoch)
    assert found is not None
    assert found.state == "launching"
    assert found.request_sha == req_sha

    # Blind relaunch over an unresolved launching intent is refused fail-closed.
    with pytest.raises(ResearchLaunchError, match="Existing launching intent"):
        recovered.ensure_started(req)

    # Repeatable cancel reconciles crashed launching intent cleanly.
    cancelled = recovered.cancel(found.job_handle, reason="reconcile crashed launch")
    assert cancelled.state == "cancelled"
    assert recovered.cancel(found.job_handle).state == "cancelled"

    # Corrupt metadata must raise ResearchLookupUncertainError (never None!).
    corrupt_path = state_root / "jobs" / "att-corrupt.json"
    corrupt_path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ResearchLookupUncertainError):
        recovered.lookup("att-corrupt")

    cleanup_staged_exchange(staged.root)


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_local_cancel_reaps_child_despite_unrelated_inaccessible_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    from forgecruise.research import process

    if platform == "linux" and sys.platform != "linux":
        pytest.skip("Requires Linux procfs")
    repo = tmp_path / "repo"
    req = _make_request(_init_repo(repo))
    staged = stage_research_exchange(
        tmp_path / "exchange", request=req, repo_root=repo, program_md="test", public_plan={}
    )
    binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
        executable="/bin/sleep",
        fixed_argv=["30"],
    )
    adapter = LocalProcessResearchAdapter(
        backend_name="sandbox-runner",
        binding=binding,
        policy=ResearchPolicyConfig(
            enabled=True,
            allowed_backends=["sandbox-runner"],
            require_isolated_for_untrusted=False,
            backend_bindings={"sandbox-runner": binding},
        ),
        state_root=tmp_path / "state",
        exchange_paths={req.attempt_id: staged},
        cancel_grace_sec=0.3,
    )
    # No background poller to reap a zombie on behalf of cancel().
    monkeypatch.setattr(adapter, "_watch_process", lambda **kw: None)
    monkeypatch.setattr(sys, "platform", platform)
    job = adapter.ensure_started(req)
    worker = adapter._procs[req.attempt_id]
    unrelated = subprocess.Popen(["/bin/sleep", "30"])
    try:
        if platform == "linux":
            read_bytes = Path.read_bytes

            def restricted(path: Path) -> bytes:
                if path == Path(f"/proc/{unrelated.pid}/environ"):
                    raise PermissionError("non-dumpable peer")
                return read_bytes(path)

            monkeypatch.setattr(Path, "read_bytes", restricted)
            record = adapter._read_record_by_handle(job.job_handle)
            # A restart between spawn and PID persistence must still find the supervisor.
            record.update(pid=None, start_marker=None)
            assert process._recover_process(record)
            assert record["pid"] == worker.pid
        assert adapter.cancel(job.job_handle).state == "cancelled"
        assert worker.returncode is not None
        assert unrelated.poll() is None
        assert adapter.cancel(job.job_handle).state == "cancelled"
    finally:
        unrelated.kill()
        unrelated.wait()
        if worker.poll() is None:
            worker.terminate()
        worker.wait(timeout=5)
        cleanup_staged_exchange(staged.root)


def test_proc_stat_racing_exit_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    from forgecruise.research import process

    def vanished(*args: object, **kwargs: object) -> str:
        raise ProcessLookupError("process exited during read")

    monkeypatch.setattr(Path, "read_text", vanished)
    assert process._read_linux_proc_stat(123) is None


@pytest.mark.skipif(sys.platform != "linux", reason="Linux PR_SET_CHILD_SUBREAPER test")
def test_local_adapter_supervise_reaps_detached_grandchild_and_sanitizes_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    base_oid = _init_repo(repo)
    req = _make_request(base_oid, wall_seconds=30)

    monkeypatch.setenv("GITHUB_TOKEN", "ghp_must_not_leak")
    monkeypatch.setenv("OPENAI_API_KEY", "sk_must_not_leak")

    pid_file = tmp_path / "grandchild.pid"
    env_dump = tmp_path / "env_dump.json"
    worker_py = tmp_path / "worker.py"
    worker_py.write_text(
        f"""#!{sys.executable}
import json, os, subprocess, sys, time
from pathlib import Path

Path({str(env_dump)!r}).write_text(json.dumps(dict(os.environ)), encoding="utf-8")
gc = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    env={{}},  # No job handle. Only the Linux subreaper can track this process.
    start_new_session=True,
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
Path({str(pid_file)!r}).write_text(str(gc.pid), encoding="utf-8")
time.sleep(60)
""",
        encoding="utf-8",
    )
    worker_py.chmod(0o755)

    staged = stage_research_exchange(
        tmp_path / "ex-gc",
        request=req,
        repo_root=repo,
        program_md="# Program\n",
        public_plan={"scenarios": ["s1"]},
    )
    binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
        executable=str(worker_py),
    )
    policy = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["sandbox-runner"],
        require_isolated_for_untrusted=False,
        backend_bindings={"sandbox-runner": binding},
    )
    adapter = LocalProcessResearchAdapter(
        backend_name="sandbox-runner",
        binding=binding,
        policy=policy,
        state_root=tmp_path / "state-gc",
        exchange_paths={req.attempt_id: staged},
        cancel_grace_sec=1.5,
    )

    job = adapter.ensure_started(req)
    assert job.state == "running"

    # Wait for detached grandchild PID file.
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not pid_file.exists():
        time.sleep(0.05)
    assert pid_file.exists(), "Worker failed to launch detached grandchild"
    gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert not _is_pid_dead_or_zombie(gc_pid)

    # Verify sanitized env stripped host secrets & isolated HOME/TMPDIR into scratch/.
    seen_env = json.loads(env_dump.read_text(encoding="utf-8"))
    assert "GITHUB_TOKEN" not in seen_env
    assert "OPENAI_API_KEY" not in seen_env
    assert seen_env["HOME"].startswith(str(staged.scratch_dir))
    assert seen_env["TMPDIR"].startswith(str(staged.scratch_dir))

    # Collect while still running must be refused.
    try:
        with pytest.raises(ResearchBackendError, match="wait for writer termination"):
            adapter.collect(job.job_handle)

        cancelled = adapter.cancel(job.job_handle, reason="stop test")
        assert cancelled.state == "cancelled"

        # Wait briefly and verify detached grandchild was reaped by _supervise.py subreaper.
        reap_deadline = time.monotonic() + 2.0
        while time.monotonic() < reap_deadline and not _is_pid_dead_or_zombie(gc_pid):
            time.sleep(0.05)
        assert _is_pid_dead_or_zombie(gc_pid), f"Detached grandchild {gc_pid} survived cancel()"
    finally:
        adapter.cancel(job.job_handle, reason="cleanup")
        cleanup_staged_exchange(staged.root)


def test_local_adapter_end_to_end_store_prelaunch_events_and_collect(tmp_path: Path) -> None:
    """Verify SQLite v9 prelaunch CAS, streaming events(), and post-exit sealed collect()."""
    from forgecruise.store import RuntimeStore

    repo = tmp_path / "repo"
    base_oid = _init_repo(repo)
    store = RuntimeStore(tmp_path / "runtime.db")
    try:
        budget = ResearchBudget(wall_seconds=30, output_bytes=1024 * 1024)
        claimed = store.claim_research_attempt(
            project_id="demo",
            spec_id="SPIKE-001",
            spec_sha=DIGEST_A,
            base_oid=base_oid,
            policy_sha=DIGEST_B,
            backend="sandbox-runner",
            budget=budget,
            branch_name="fc/SPIKE-001",
            target_branch="main",
        )
        assert claimed is not None
        _run, attempt = claimed
        assert attempt.substate == "staging"

        req = _make_request(
            base_oid, attempt_id=attempt.attempt_id, epoch=attempt.epoch, wall_seconds=30
        )
        req_sha = compute_research_request_sha(req)

        worker = tmp_path / "ok_worker.py"
        worker.write_text(
            f"""#!{sys.executable}
import hashlib, json, os
from pathlib import Path

out_dir = Path(os.environ["FORGECRUISE_RESEARCH_OUT_DIR"])
req_sha = os.environ["FORGECRUISE_RESEARCH_REQUEST_SHA"]
blobs = out_dir / "blobs"
blobs.mkdir(parents=True, exist_ok=True)
report = b"# Clean Report\\nAll checks passed.\\n"
(blobs / "report.md").write_bytes(report)
report_sha = hashlib.sha256(report).hexdigest()

trial = {{
    "trial_id": "t-1",
    "parent_trial_id": None,
    "seq": 1,
    "candidate_sha": None,
    "seed": 0,
    "scenario_ids": ["s1"],
    "claimed_score": 0.88,
    "state": "completed",
    "evidence_digests": [],
}}
ev_line = json.dumps(trial, sort_keys=True, separators=(",", ":")) + "\\n"
ev_bytes = ev_line.encode("utf-8")
(out_dir / "events.jsonl").write_bytes(ev_bytes)
journal_sha = hashlib.sha256(ev_bytes).hexdigest()

bundle = {{
    "request_sha": req_sha,
    "journal_sha": journal_sha,
    "final_seq": 1,
    "files": [{{
        "path": "blobs/report.md",
        "sha256": report_sha,
        "size_bytes": len(report),
        "media_type": "text/markdown",
        "role": "report",
    }}],
    "trials": [trial],
    "report_sha": report_sha,
    "finalist_patch_sha": None,
}}
(out_dir / "bundle.json").write_text(
    json.dumps(bundle, sort_keys=True, separators=(",", ":")), encoding="utf-8"
)
""",
            encoding="utf-8",
        )
        worker.chmod(0o755)

        staged = stage_research_exchange(
            tmp_path / "ex-e2e",
            request=req,
            repo_root=repo,
            program_md="# Program\n",
            public_plan={"scenarios": ["s1"]},
        )
        binding = ResearchBackendBinding(
            isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
            executable=str(worker),
        )
        policy = ResearchPolicyConfig(
            enabled=True,
            allowed_backends=["sandbox-runner"],
            require_isolated_for_untrusted=False,
            backend_bindings={"sandbox-runner": binding},
        )
        adapter = LocalProcessResearchAdapter(
            backend_name="sandbox-runner",
            binding=binding,
            policy=policy,
            state_root=tmp_path / "state-e2e",
            store=store,
            exchange_paths={req.attempt_id: staged},
        )

        job = adapter.ensure_started(req)
        persisted = store.get_research_attempt(attempt.attempt_id)
        assert persisted is not None
        assert persisted.substate == "launching"
        assert persisted.request_sha == req_sha
        assert persisted.job_handle == job.job_handle

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            st = adapter.status(job.job_handle)
            if st.state == "succeeded":
                break
            time.sleep(0.05)
        final_status = adapter.status(job.job_handle)
        assert final_status.state == "succeeded"
        assert final_status.exit_code == 0

        streamed = adapter.events(job.job_handle, after_seq=0)
        assert len(streamed) == 1
        assert streamed[0].seq == 1

        bundle = adapter.collect(job.job_handle)
        assert bundle.request_sha == req_sha
        assert bundle.final_seq == 1
        cleanup_staged_exchange(staged.root)
    finally:
        store.close()


def test_container_adapter_capabilities_hardened_argv_uncertain_lookup_and_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    base_oid = _init_repo(repo)
    req = _make_request(base_oid)
    req_sha = compute_research_request_sha(req)

    staged = stage_research_exchange(
        tmp_path / "ex-docker",
        request=req,
        repo_root=repo,
        program_md="# Program\n",
        public_plan={"scenarios": ["s1"]},
    )
    binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.ISOLATED_CONTAINER,
        image_digest=PINNED_IMAGE,
        fixed_argv=["python3", "/opt/runner.py"],
        resource_limits={"cpus": 2, "memory": "2g", "pids_limit": 128},
    )
    policy = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["sandbox-runner"],
        require_isolated_for_untrusted=True,
        backend_bindings={"sandbox-runner": binding},
    )
    adapter = ContainerResearchAdapter(
        backend_name="sandbox-runner",
        binding=binding,
        policy=policy,
        state_root=tmp_path / "state-docker",
        exchange_paths={req.attempt_id: staged},
    )
    assert adapter.isolation_capability == ResearchIsolationMode.ISOLATED_CONTAINER

    # Fail closed when docker binary is unavailable (never downgrade to trusted_local).
    monkeypatch.setattr("forgecruise.research.process.resolve_docker_bin", lambda _b=None: None)
    with pytest.raises(ResearchIsolationViolationError, match="without downgrading"):
        adapter.validate_container_capabilities()

    # Fail closed when pinned image is absent locally (--pull=never).
    monkeypatch.setattr(
        "forgecruise.research.process.resolve_docker_bin", lambda _b=None: "/usr/bin/docker"
    )
    monkeypatch.setattr(
        "forgecruise.research.process.inspect_docker_image_id",
        lambda *_a, **_kw: (None, "No such image", False),
    )
    with pytest.raises(ResearchIsolationViolationError, match="--pull=never"):
        adapter.validate_container_capabilities()

    # Verify hardened argv when image resolves cleanly.
    monkeypatch.setattr(
        "forgecruise.research.process.inspect_docker_image_id",
        lambda *_a, **_kw: (IMAGE_ID, None, False),
    )
    docker_bin, img_id, limits = adapter.validate_container_capabilities()
    env_file = tmp_path / "test.env"
    env_file.write_text("LANG=C.UTF-8\n", encoding="utf-8")
    argv = adapter.build_docker_run_argv(
        docker_bin=docker_bin,
        image_id=img_id,
        container_name="fc-res-test",
        request=req,
        request_sha=req_sha,
        staged=staged,
        env_file=env_file,
        limits=limits,
    )
    assert "--rm" in argv
    assert "--init" in argv
    assert "--pull=never" in argv
    assert "--cap-drop=ALL" in argv
    assert "--security-opt=no-new-privileges:true" in argv
    assert "--read-only" in argv
    assert argv[argv.index("--network") + 1] == "none"
    assert argv[argv.index("--cpus") + 1] == "2.0"
    assert argv[argv.index("--memory") + 1] == "2g"
    assert argv[argv.index("--pids-limit") + 1] == "128"
    assert f"{staged.in_dir.resolve()}:/research/in:ro" in argv
    assert f"{staged.scratch_dir.resolve()}:/research/scratch:rw" in argv
    assert f"{staged.out_dir.resolve()}:/research/out:rw" in argv
    assert not any("docker.sock" in tok for tok in argv)

    # Simulate persisted running container record + daemon transport error -> UncertainError.
    rec = adapter._persist_launch_intent(
        request=req,
        request_sha=req_sha,
        job_handle=f"docker:{req.attempt_id}:e1:{req_sha[:12]}",
        staged=staged,
        extra={"container_name": "fc-res-test", "image_id": IMAGE_ID, "docker_bin": docker_bin},
    )
    rec["state"] = "running"
    adapter._write_record(rec)

    def _daemon_down(cmd: list[str], **_kw: Any) -> BoundedSubprocessResult:
        if cmd[1] == "inspect":
            return BoundedSubprocessResult(
                returncode=1,
                stdout="",
                stderr="Cannot connect to the Docker daemon at unix:///var/run/docker.sock",
                duration_ms=5,
            )
        return BoundedSubprocessResult(returncode=1, stdout="", stderr="daemon down", duration_ms=5)

    monkeypatch.setattr("forgecruise.research.process.run_subprocess_bounded", _daemon_down)
    with pytest.raises(ResearchLookupUncertainError, match="Cannot connect to the Docker daemon"):
        adapter.lookup(req.attempt_id)
    with pytest.raises(ResearchCancelError, match="cancellation unconfirmed"):
        adapter.cancel(rec["job_handle"])

    with monkeypatch.context() as mp:
        payload: dict[str, Any] = {}
        mp.setattr(adapter, "_inspect_container_raw", lambda *_: ("present", payload, ""))
        with pytest.raises(ResearchLookupUncertainError):
            adapter.lookup(req.attempt_id)
        state = {"Status": "created", "Running": False, "ExitCode": 0}
        payload["State"] = state
        assert adapter.status(rec["job_handle"]).state == "launching"
        with pytest.raises(ResearchBackendError, match="writer termination"):
            adapter.collect_sealed(rec["job_handle"])
        for status in ("restarting", "removing", "dead", "unknown"):
            state["Status"] = status
            with pytest.raises(ResearchLookupUncertainError):
                adapter.lookup(req.attempt_id)
        state.update(Status="running", Running=True)
        # A client-side error cannot prove that the daemon stopped the writer.
        with subprocess.Popen([sys.executable, "-c", "raise SystemExit(125)"]) as cli:
            assert cli.wait() == 125
            adapter._procs[req.attempt_id] = cli
            assert adapter.status(rec["job_handle"]).state == "running"
            with mp.context() as posix:
                posix.setattr(sys, "platform", "darwin")
                adapter._write_record(rec)
                adapter._procs[req.attempt_id] = cli
                assert adapter.status(rec["job_handle"]).state == "running"
                # The persisted CLI exit remains authoritative on a later poll.
                assert adapter.status(rec["job_handle"]).state == "running"
                # After restart with only a dead PID, consult the daemon directly.
                adapter._write_record({**rec, "pid": cli.pid})
                assert adapter.status(rec["job_handle"]).state == "running"
                adapter._write_record(rec)
                with pytest.raises(ResearchLookupUncertainError, match="/proc"):
                    adapter.lookup(req.attempt_id)
                adapter._write_record({**rec, "cli_exit_code": False})
                with pytest.raises(ResearchLookupUncertainError, match="invalid cli_exit_code"):
                    adapter.lookup(req.attempt_id)
                adapter._write_record({**rec, "cli_exit_code": 125})
        state.update(Status="exited", Running=False, ExitCode=True)
        with pytest.raises(ResearchLookupUncertainError):
            adapter.lookup(req.attempt_id)
        state.update(ExitCode=0, OOMKilled=True)
        assert adapter.status(rec["job_handle"]).state == "failed"
        adapter._write_record(rec)
        state["OOMKilled"] = False
        assert adapter.status(rec["job_handle"]).state == "succeeded"
        adapter._write_record(rec)

    # Confirmed absence after docker rm -f succeeds cleanly and is idempotent.
    def _rm_and_absent(cmd: list[str], **_kw: Any) -> BoundedSubprocessResult:
        if cmd[1] == "rm":
            return BoundedSubprocessResult(
                returncode=0, stdout="fc-res-test\n", stderr="", duration_ms=5
            )
        return BoundedSubprocessResult(
            returncode=1,
            stdout="",
            stderr="Error: No such object: fc-res-test",
            duration_ms=5,
        )

    monkeypatch.setattr("forgecruise.research.process.run_subprocess_bounded", _rm_and_absent)
    cancelled = adapter.cancel(rec["job_handle"], reason="budget done")
    assert cancelled.state == "cancelled"
    assert adapter.cancel(rec["job_handle"]).state == "cancelled"
    cleanup_staged_exchange(staged.root)


# ----------------------------------------------------------------------
# 4. Round-1 Review Regression Tests (f1..f11)
# ----------------------------------------------------------------------


def test_exchange_rejects_deleted_prior_history_unlogged_trials_and_float_overflow(
    tmp_path: Path,
) -> None:
    """Regressions f1, f4, f6: prior deletion, unlogged bundle trials, and 1e500/-1e500."""
    # f6: Out-of-range float literals must be rejected before propagating inf/-inf.
    for payload in (b'{"v": 1e500}', b'{"v": -1e500}'):
        with pytest.raises(ExchangeValidationError, match="Non-finite JSON float literal"):
            parse_untrusted_json_bytes(payload)

    # f1: Deleting or truncating historical events present in prior_seq_hashes must fail closed.
    req = _make_request("1" * 40)
    req_sha = compute_research_request_sha(req)
    t1 = ExperimentTrial(trial_id="t-1", seq=1, state="failed", claimed_score=0.1)
    t2 = ExperimentTrial(trial_id="t-2", seq=2, state="completed", claimed_score=0.9)
    t1_hash = compute_event_seq_hash(t1)

    events_path = tmp_path / "events.jsonl"
    events_path.write_bytes(canonical_json_bytes(t2) + b"\n")
    with pytest.raises(ExchangeSeqConflictError, match="truncation/deletion"):
        read_events_jsonl(events_path, after_seq=1, prior_seq_hashes={1: t1_hash})

    # Deleting events.jsonl entirely after prior seqs were observed also raises conflict.
    events_path.unlink()
    with pytest.raises(ExchangeSeqConflictError, match="disappeared"):
        read_events_jsonl(events_path, after_seq=1, prior_seq_hashes={1: t1_hash})

    # Sealing with deleted historical seq=1 must fail even when journal_sha/final_seq match file.
    out_erased = tmp_path / "out-erased"
    _write_valid_out_dir(out_erased, request_sha=req_sha, trials=[t2], extra_events=[t2])
    with pytest.raises(ExchangeSeqConflictError, match="truncation/deletion"):
        seal_artifact_bundle(
            out_erased,
            tmp_path / "store-erased",
            expected_request_sha=req_sha,
            max_output_bytes=10**6,
            prior_seq_hashes={1: t1_hash},
        )

    # f4: Unlogged/fabricated trials in bundle.trials (while journal only logged progress) rejected.
    out_unlogged = tmp_path / "out-unlogged"
    prog = ResearchProgress(
        attempt_id=req.attempt_id,
        seq=1,
        substate="executing",
        recorded_at="2026-12-30T00:00:00Z",
    )
    fake_trial = ExperimentTrial(trial_id="t-fake", seq=1, state="completed", claimed_score=0.99)
    _write_valid_out_dir(
        out_unlogged,
        request_sha=req_sha,
        trials=[fake_trial],
        extra_events=[prog],
    )
    with pytest.raises(ExchangeValidationError, match="Unlogged/fabricated trial"):
        seal_artifact_bundle(
            out_unlogged,
            tmp_path / "store-unlogged",
            expected_request_sha=req_sha,
            max_output_bytes=10**6,
        )


def test_recursive_submodules_use_canonical_repo_keys_and_allow_depth_4_leaves(
    tmp_path: Path,
) -> None:
    """Regression f5: recursive submodule keys use full repo-relative paths and allow depth 4."""
    # Build 4-level chain: parent -> l1 -> l2 -> l3 -> l4 (leaf with 0 nested gitlinks).
    r4 = tmp_path / "r4"
    oid4 = _init_repo(r4)
    (r4 / "leaf.txt").write_text("depth4\n", encoding="utf-8")
    _git(r4, "add", "leaf.txt")
    _git(r4, "commit", "-m", "leaf")
    oid4 = _git(r4, "rev-parse", "HEAD")

    r3 = tmp_path / "r3"
    _init_repo(r3)
    _git(r3, "update-index", "--add", "--cacheinfo", f"160000,{oid4},d4")
    _git(r3, "commit", "-m", "add d4")
    oid3 = _git(r3, "rev-parse", "HEAD")

    r2 = tmp_path / "r2"
    _init_repo(r2)
    _git(r2, "update-index", "--add", "--cacheinfo", f"160000,{oid3},d3")
    _git(r2, "commit", "-m", "add d3")
    oid2 = _git(r2, "rev-parse", "HEAD")

    r1 = tmp_path / "r1"
    _init_repo(r1)
    _git(r1, "update-index", "--add", "--cacheinfo", f"160000,{oid2},d2")
    _git(r1, "commit", "-m", "add d2")
    oid1 = _git(r1, "rev-parse", "HEAD")

    parent = tmp_path / "parent"
    _init_repo(parent)
    _git(parent, "update-index", "--add", "--cacheinfo", f"160000,{oid1},libs/d1")
    _git(parent, "commit", "-m", "add d1")
    base_oid = _git(parent, "rev-parse", "HEAD")

    mirrors = {
        "libs/d1": str(r1),
        "libs/d1/d2": str(r2),
        "libs/d1/d2/d3": str(r3),
        "libs/d1/d2/d3/d4": str(r4),
    }
    req = _make_request(base_oid)
    staged = stage_research_exchange(
        tmp_path / "ex-rec",
        request=req,
        repo_root=parent,
        program_md="# Program\n",
        public_plan={"scenarios": ["s1"]},
        submodules=SubmoduleMode.RECURSIVE,
        submodule_mirrors=mirrors,
    )
    try:
        leaf_file = staged.snapshot_dir / "libs" / "d1" / "d2" / "d3" / "d4" / "leaf.txt"
        assert leaf_file.is_file()
        assert leaf_file.read_text(encoding="utf-8") == "depth4\n"
    finally:
        cleanup_staged_exchange(staged.root)


def test_process_lookup_races_uncertain_metadata_cancel_ordering_and_timeout_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regressions f2, f3, f7, f8, f9, f10, f11 across local and container adapters."""
    from forgecruise.store import RuntimeStore

    repo = tmp_path / "repo"
    base_oid = _init_repo(repo)
    req = _make_request(base_oid, wall_seconds=30)
    req_sha = compute_research_request_sha(req)

    script = tmp_path / "ok.sh"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)
    local_binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
        executable=str(script),
    )
    local_policy = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["sandbox-runner"],
        require_isolated_for_untrusted=False,
        backend_bindings={"sandbox-runner": local_binding},
    )

    # f7a: Missing jobs_dir must raise ResearchLookupUncertainError (never None!).
    state_f7 = tmp_path / "state-f7"
    local_f7 = LocalProcessResearchAdapter(
        backend_name="sandbox-runner",
        binding=local_binding,
        policy=local_policy,
        state_root=state_f7,
    )
    (state_f7 / "jobs").rmdir()
    with pytest.raises(ResearchLookupUncertainError, match="jobs directory"):
        local_f7.lookup(req.attempt_id)

    # f7b: SQLite prelaunch committed before JSON write -> missing JSON raises UncertainError.
    store = RuntimeStore(tmp_path / "rt-f7.db")
    try:
        claimed = store.claim_research_attempt(
            project_id="demo",
            spec_id="SPIKE-001",
            spec_sha=DIGEST_A,
            base_oid=base_oid,
            policy_sha=DIGEST_B,
            backend="sandbox-runner",
            budget=ResearchBudget(wall_seconds=30),
            branch_name="fc/SPIKE-001",
            target_branch="main",
        )
        assert claimed is not None
        _run, att = claimed
        store.finalize_research_prelaunch(
            att.attempt_id, att.epoch, request_sha=req_sha, job_handle="local:h1"
        )
        local_with_store = LocalProcessResearchAdapter(
            backend_name="sandbox-runner",
            binding=local_binding,
            policy=local_policy,
            state_root=tmp_path / "state-f7b",
            store=store,
        )
        with pytest.raises(ResearchLookupUncertainError, match="SQLite records attempt"):
            local_with_store.lookup(att.attempt_id)
    finally:
        store.close()

    # f3: LocalProcessResearchAdapter.lookup finalizes clean exit-0 from self._procs (no race).
    staged = stage_research_exchange(
        tmp_path / "ex-f3",
        request=req,
        repo_root=repo,
        program_md="# P\n",
        public_plan={"scenarios": ["s1"]},
    )
    try:
        local_f3 = LocalProcessResearchAdapter(
            backend_name="sandbox-runner",
            binding=local_binding,
            policy=local_policy,
            state_root=tmp_path / "state-f3",
            exchange_paths={req.attempt_id: staged},
        )
        rec = local_f3._persist_launch_intent(
            request=req,
            request_sha=req_sha,
            job_handle=f"local:{req.attempt_id}:e1:{req_sha[:12]}",
            staged=staged,
            extra={"pid": 999999, "start_marker": "123"},
        )
        rec["state"] = "running"
        local_f3._write_record(rec)

        class _FakeExitedProc:
            def __init__(self, rc: int | None) -> None:
                self._rc = rc
                self.returncode = rc
                self.terminated = False

            def poll(self) -> int | None:
                return self._rc

            def terminate(self) -> None:
                self.terminated = True
                self._rc = 143
                self.returncode = 143

            def kill(self) -> None:
                self.terminated = True
                self._rc = 137
                self.returncode = 137

            def wait(self, timeout: float | None = None) -> int:
                _ = timeout
                return self._rc if self._rc is not None else 0

        local_f3._procs[req.attempt_id] = _FakeExitedProc(0)  # type: ignore[assignment]
        found_f3 = local_f3.lookup(req.attempt_id)
        assert found_f3 is not None
        assert found_f3.state == "succeeded"
        assert found_f3.exit_code == 0

        # f10: cancel() fails closed when /proc handle scan is unavailable for launching crash.
        rec_f10 = local_f3._persist_launch_intent(
            request=_make_request(base_oid, attempt_id="att-f10-e1"),
            request_sha=req_sha,
            job_handle="local:att-f10-e1:e1:" + req_sha[:12],
            staged=staged,
            extra={"pid": None, "start_marker": None},
        )
        monkeypatch.setattr(
            "forgecruise.research.process._scan_proc_for_handle", lambda _h: ([], False)
        )
        with pytest.raises(ResearchCancelError, match="/proc handle scan unavailable"):
            local_f3.cancel(rec_f10["job_handle"])

        # f8: _select_root_handle_pid picks ancestor PID and lookup stays running while alive.
        monkeypatch.setattr(
            "forgecruise.research.process._read_linux_proc_stat",
            lambda p: ("S", 1, "100") if p == 200 else ("S", 200, "105"),
        )
        monkeypatch.setattr(
            "forgecruise.research.process._is_pid_matching_alive",
            lambda p, _sm: p in {200, 201},
        )
        monkeypatch.setattr(
            "forgecruise.research.process._scan_proc_for_handle",
            lambda _h: ([201, 200], True),
        )
        rec_f8 = local_f3._persist_launch_intent(
            request=_make_request(base_oid, attempt_id="att-f8-e1"),
            request_sha=req_sha,
            job_handle="local:att-f8-e1:e1:" + req_sha[:12],
            staged=staged,
            extra={"pid": 999, "start_marker": "999"},
        )
        rec_f8["state"] = "running"
        local_f3._write_record(rec_f8)
        found_f8 = local_f3.lookup("att-f8-e1")
        assert found_f8 is not None
        assert found_f8.state == "running"
        persisted_f8 = local_f3._read_record_by_attempt("att-f8-e1")
        assert persisted_f8 is not None
        assert persisted_f8["pid"] == 200  # Selected root supervisor PID, not child 201!

        # f2 & f11: ContainerResearchAdapter.lookup checks self._procs first (startup & --rm exit)
        # and cancel() stops docker run CLI BEFORE docker rm -f + docker inspect.
        c_binding = ResearchBackendBinding(
            isolation_mode=ResearchIsolationMode.ISOLATED_CONTAINER,
            image_digest=PINNED_IMAGE,
        )
        c_policy = ResearchPolicyConfig(
            enabled=True,
            allowed_backends=["sandbox-runner"],
            require_isolated_for_untrusted=True,
            backend_bindings={"sandbox-runner": c_binding},
        )
        c_adapter = ContainerResearchAdapter(
            backend_name="sandbox-runner",
            binding=c_binding,
            policy=c_policy,
            state_root=tmp_path / "state-f2",
            exchange_paths={req.attempt_id: staged},
        )
        c_rec = c_adapter._persist_launch_intent(
            request=req,
            request_sha=req_sha,
            job_handle=f"docker:{req.attempt_id}:e1:{req_sha[:12]}",
            staged=staged,
            extra={
                "container_name": "fc-res-f2",
                "image_id": IMAGE_ID,
                "docker_bin": "/usr/bin/docker",
            },
        )
        c_rec["state"] = "running"
        c_adapter._write_record(c_rec)

        # Startup race: proc is still running (poll()==None), docker inspect must NOT mark failed!
        c_proc_running = _FakeExitedProc(None)
        c_adapter._procs[req.attempt_id] = c_proc_running  # type: ignore[assignment]
        assert c_adapter.lookup(req.attempt_id).state == "running"  # type: ignore[union-attr]

        # f11: cancel() terminates proc BEFORE invoking docker rm -f / docker inspect.
        call_order: list[str] = []

        def _track_docker(cmd: list[str], **_kw: Any) -> BoundedSubprocessResult:
            assert c_proc_running.terminated, "docker CLI subprocess must stop before rm/inspect!"
            call_order.append(cmd[1])
            if cmd[1] == "rm":
                return BoundedSubprocessResult(0, "fc-res-f2\n", "", 1)
            return BoundedSubprocessResult(1, "", "Error: No such object: fc-res-f2", 1)

        monkeypatch.setattr(
            "forgecruise.research.process.resolve_docker_bin", lambda _b=None: "/usr/bin/docker"
        )
        monkeypatch.setattr("forgecruise.research.process.run_subprocess_bounded", _track_docker)
        cancelled_c = c_adapter.cancel(c_rec["job_handle"], reason="stop before orphan")
        assert cancelled_c.state == "cancelled"
        assert call_order == ["rm", "inspect"]

        # --rm exit-0 race: proc exited 0 before watcher wrote terminal state -> lookup succeeds!
        req_f2b = _make_request(base_oid, attempt_id="att-f2b-e1")
        c_rec2 = c_adapter._persist_launch_intent(
            request=req_f2b,
            request_sha=compute_research_request_sha(req_f2b),
            job_handle="docker:att-f2b-e1:e1:" + req_sha[:12],
            staged=staged,
            extra={
                "container_name": "fc-res-f2b",
                "image_id": IMAGE_ID,
                "docker_bin": "/usr/bin/docker",
            },
        )
        c_rec2["state"] = "running"
        c_adapter._write_record(c_rec2)
        c_adapter._procs[req_f2b.attempt_id] = _FakeExitedProc(0)  # type: ignore[assignment]
        looked_c2 = c_adapter.lookup(req_f2b.attempt_id)
        assert looked_c2 is not None
        assert looked_c2.state == "succeeded"
        assert looked_c2.exit_code == 0

        # f9: collect_sealed refuses sealing when wall-clock cancel was unconfirmed.
        c_rec3 = c_adapter._persist_launch_intent(
            request=_make_request(base_oid, attempt_id="att-f9-e1"),
            request_sha=req_sha,
            job_handle="docker:att-f9-e1:e1:" + req_sha[:12],
            staged=staged,
            extra={
                "container_name": "fc-res-f9",
                "image_id": IMAGE_ID,
                "docker_bin": "/usr/bin/docker",
            },
        )
        c_rec3["state"] = "failed"
        c_rec3["cancel_unconfirmed"] = True
        c_adapter._write_record(c_rec3)
        with pytest.raises(ResearchBackendError, match="cancellation was unconfirmed"):
            c_adapter.collect_sealed(c_rec3["job_handle"])
    finally:
        cleanup_staged_exchange(staged.root)


def test_timeout_watchers_retry_cancel_after_local_proc_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression r1-f1: timeout watchers retry cancel() even after proc.poll() is non-None."""
    import io

    repo = tmp_path / "repo"
    base_oid = _init_repo(repo)
    req = _make_request(base_oid, attempt_id="att-r1f1-e1", wall_seconds=1)
    req_sha = compute_research_request_sha(req)
    staged = stage_research_exchange(
        tmp_path / "ex-r1f1",
        request=req,
        repo_root=repo,
        program_md="# P\n",
        public_plan={"scenarios": ["s1"]},
    )

    class _FakeCliProc:
        def __init__(self) -> None:
            self._rc: int | None = None
            self.returncode: int | None = None
            self.stdout = io.BytesIO(b"")
            self.stderr = io.BytesIO(b"")

        def poll(self) -> int | None:
            return self._rc

        def terminate(self) -> None:
            self._rc = -15
            self.returncode = -15

        def kill(self) -> None:
            self._rc = -9
            self.returncode = -9

        def wait(self, timeout: float | None = None) -> int:
            _ = timeout
            return self._rc if self._rc is not None else 0

    try:
        # 1. ContainerResearchAdapter._watch_container retries after attempt-1 transient error.
        c_binding = ResearchBackendBinding(
            isolation_mode=ResearchIsolationMode.ISOLATED_CONTAINER,
            image_digest=PINNED_IMAGE,
        )
        c_policy = ResearchPolicyConfig(
            enabled=True,
            allowed_backends=["sandbox-runner"],
            require_isolated_for_untrusted=True,
            backend_bindings={"sandbox-runner": c_binding},
        )
        c_adapter = ContainerResearchAdapter(
            backend_name="sandbox-runner",
            binding=c_binding,
            policy=c_policy,
            state_root=tmp_path / "state-r1f1-c",
            exchange_paths={req.attempt_id: staged},
        )
        c_rec = c_adapter._persist_launch_intent(
            request=req,
            request_sha=req_sha,
            job_handle=f"docker:{req.attempt_id}:e1:{req_sha[:12]}",
            staged=staged,
            extra={
                "container_name": "fc-res-r1f1",
                "image_id": IMAGE_ID,
                "docker_bin": "/usr/bin/docker",
            },
        )
        c_rec["state"] = "running"
        c_adapter._write_record(c_rec)

        c_proc = _FakeCliProc()
        c_adapter._procs[req.attempt_id] = c_proc  # type: ignore[assignment]
        env_file = tmp_path / "r1f1.env"
        env_file.write_text("LANG=C.UTF-8\n", encoding="utf-8")

        inspect_calls = 0

        def _flaky_docker(cmd: list[str], **_kw: Any) -> BoundedSubprocessResult:
            nonlocal inspect_calls
            if cmd[1] == "rm":
                return BoundedSubprocessResult(0, "fc-res-r1f1\n", "", 1)
            inspect_calls += 1
            if inspect_calls == 1:
                return BoundedSubprocessResult(
                    1, "", "Cannot connect to the Docker daemon (transient)", 1
                )
            return BoundedSubprocessResult(1, "", "Error: No such object: fc-res-r1f1", 1)

        monkeypatch.setattr(
            "forgecruise.research.process.resolve_docker_bin", lambda _b=None: "/usr/bin/docker"
        )
        monkeypatch.setattr("forgecruise.research.process.run_subprocess_bounded", _flaky_docker)

        c_adapter._watch_container(
            attempt_id=req.attempt_id,
            job_handle=c_rec["job_handle"],
            proc=c_proc,  # type: ignore[arg-type]
            env_file=env_file,
            deadline_monotonic=time.monotonic() - 1.0,
        )
        assert inspect_calls == 2
        c_final = c_adapter._read_record_by_attempt(req.attempt_id)
        assert c_final is not None
        assert c_final["state"] == "cancelled"
        assert c_final["cancellation_confirmed"] is True

        # 2. LocalProcessResearchAdapter._watch_process retries after proc exits on cancel error.
        script = tmp_path / "noop.sh"
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
        l_binding = ResearchBackendBinding(
            isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
            executable=str(script),
        )
        l_policy = ResearchPolicyConfig(
            enabled=True,
            allowed_backends=["sandbox-runner"],
            require_isolated_for_untrusted=False,
            backend_bindings={"sandbox-runner": l_binding},
        )
        l_adapter = LocalProcessResearchAdapter(
            backend_name="sandbox-runner",
            binding=l_binding,
            policy=l_policy,
            state_root=tmp_path / "state-r1f1-l",
            exchange_paths={req.attempt_id: staged},
        )
        l_rec = l_adapter._persist_launch_intent(
            request=req,
            request_sha=req_sha,
            job_handle=f"local:{req.attempt_id}:e1:{req_sha[:12]}",
            staged=staged,
            extra={"pid": 999999, "start_marker": "123"},
        )
        l_rec["state"] = "running"
        l_adapter._write_record(l_rec)

        l_proc = _FakeCliProc()
        l_adapter._procs[req.attempt_id] = l_proc  # type: ignore[assignment]
        cancel_calls = 0

        def _flaky_local_cancel(job_handle: str, *, reason: str = "") -> Any:
            nonlocal cancel_calls
            cancel_calls += 1
            l_proc.terminate()
            if cancel_calls == 1:
                raise ResearchCancelError("stubborn descendant survived attempt 1")
            rec = l_adapter._read_record_by_handle(job_handle)
            rec["state"] = "cancelled"
            rec["substate"] = "cancelled"
            rec["cancellation_confirmed"] = True
            rec["detail"] = reason
            l_adapter._write_record(rec)
            return rec

        monkeypatch.setattr(l_adapter, "cancel", _flaky_local_cancel)
        l_adapter._watch_process(
            attempt_id=req.attempt_id,
            job_handle=l_rec["job_handle"],
            proc=l_proc,  # type: ignore[arg-type]
            deadline_monotonic=time.monotonic() - 1.0,
        )
        assert cancel_calls == 2
        l_final = l_adapter._read_record_by_attempt(req.attempt_id)
        assert l_final is not None
        assert l_final["state"] == "cancelled"
        assert l_final["cancellation_confirmed"] is True
    finally:
        cleanup_staged_exchange(staged.root)


def test_journal_limits_sequence_and_gap_diagnostics(tmp_path: Path) -> None:
    out = tmp_path / "out"
    sparse = ExperimentTrial(trial_id="sparse", seq=4096, state="completed")
    _write_valid_out_dir(out, request_sha=DIGEST_A, trials=[sparse])
    sample = read_events_jsonl(out / "events.jsonl").missing_seqs
    assert sample == tuple(range(1, 33))

    huge = sparse.model_copy(update={"seq": 10**12})
    _write_valid_out_dir(out, request_sha=DIGEST_A, trials=[huge])
    with pytest.raises(ExchangeValidationError, match="invalid seq"):
        read_events_jsonl(out / "events.jsonl")
    with pytest.raises(ExchangeValidationError, match="invalid seq"):
        seal_artifact_bundle(
            out, tmp_path / "store", expected_request_sha=DIGEST_A, max_output_bytes=10000
        )


def test_duplicate_trial_id_cannot_replace_pinned_failure(tmp_path: Path) -> None:
    out = tmp_path / "out"
    failed = ExperimentTrial(trial_id="same", seq=1, state="failed")
    win = ExperimentTrial(trial_id="same", seq=2, state="completed")
    _write_valid_out_dir(out, request_sha=DIGEST_A, trials=[win], extra_events=[failed, win])
    prior = {1: compute_event_seq_hash(failed)}
    with pytest.raises(ExchangeValidationError, match="Duplicate journal trial_id"):
        read_events_jsonl(out / "events.jsonl", after_seq=1, prior_seq_hashes=prior)
    with pytest.raises(ExchangeValidationError, match="Duplicate journal trial_id"):
        seal_artifact_bundle(
            out,
            tmp_path / "store",
            expected_request_sha=DIGEST_A,
            max_output_bytes=10000,
            prior_seq_hashes=prior,
        )


def test_empty_directory_quota_is_cumulative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("forgecruise.research.exchange.MAX_BUNDLE_FILES", 1)
    out = tmp_path / "out"
    for group in range(12):
        for child in range(12):
            (out / str(group) / str(child)).mkdir(parents=True)
    with pytest.raises(ExchangeQuotaExceededError, match="entry count"):
        seal_artifact_bundle(
            out, tmp_path / "store", expected_request_sha=DIGEST_A, max_output_bytes=1
        )


@pytest.mark.skipif(sys.platform != "linux", reason="Linux process recovery")
def test_prelaunch_validation_handle_recovery_and_uncertain_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forgecruise.research import process

    repo = tmp_path / "repo"
    req = _make_request(_init_repo(repo), attempt_id="a" * 128, epoch=10**12)
    staged = stage_research_exchange(
        tmp_path / "exchange", request=req, repo_root=repo, program_md="test", public_plan={}
    )
    binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL, executable="/bin/true"
    )
    policy = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["sandbox-runner"],
        require_isolated_for_untrusted=False,
        backend_bindings={"sandbox-runner": binding},
    )

    def crash(job: Any) -> None:
        assert len(job.job_handle) <= 128
        raise RuntimeError("intent persisted")

    adapter = LocalProcessResearchAdapter(
        backend_name="sandbox-runner",
        binding=binding,
        policy=policy,
        state_root=tmp_path / "state",
        exchange_paths={req.attempt_id: staged},
        on_launch_intent_persisted=crash,
    )

    def reject_env(**kwargs: object) -> None:
        raise ResearchLaunchError("invalid environment")

    with monkeypatch.context() as mp:
        mp.setattr(adapter, "_build_env", reject_env)
        with pytest.raises(ResearchLaunchError, match="invalid environment"):
            adapter.ensure_started(req)
    assert adapter.lookup(req.attempt_id) is None
    with pytest.raises(RuntimeError, match="intent persisted"):
        adapter.ensure_started(req)
    record = adapter._read_record_by_attempt(req.attempt_id)
    assert record is not None
    handle = record["job_handle"]
    adapter._handle_index_path(handle).unlink()
    assert adapter.status(handle).state == "launching"

    assert not process._is_pid_matching_alive(os.getpid(), None)
    assert record["launch_ticks"] > 0
    record.update(pid=99999999, start_marker="123", state="running")
    adapter._write_record(record)
    with monkeypatch.context() as mp:
        mp.setattr(process, "_scan_proc_for_handle", lambda _: ([], False))
        with pytest.raises(ResearchLookupUncertainError, match="/proc"):
            adapter.collect_sealed(handle)

    def denied(*args: object, **kwargs: object) -> None:
        raise PermissionError("inaccessible")

    with monkeypatch.context() as mp:
        mp.setattr(Path, "read_text", denied)
        with pytest.raises(ResearchLookupUncertainError, match="inaccessible"):
            adapter.lookup(req.attempt_id)
    for stat_result in (None, ("Z", 1, "20")):
        with monkeypatch.context() as mp:
            mp.setattr(process, "_scan_proc_for_handle", lambda _: ([99], True))
            mp.setattr(process, "_read_linux_proc_stat", lambda _, result=stat_result: result)
            with pytest.raises(ResearchLookupUncertainError, match="disappeared"):
                adapter.lookup(req.attempt_id)
        assert adapter._read_record_by_attempt(req.attempt_id) == record
    adapter._handle_index_path(handle).unlink()
    assert adapter.cancel(handle).state == "cancelled"
    cleanup_staged_exchange(staged.root)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux process recovery")
def test_container_restart_recovers_cli_before_confirming_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forgecruise.research import process

    repo = tmp_path / "repo"
    req = _make_request(_init_repo(repo), attempt_id="b" * 128)
    staged = stage_research_exchange(
        tmp_path / "exchange", request=req, repo_root=repo, program_md="test", public_plan={}
    )
    binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.ISOLATED_CONTAINER, image_digest=PINNED_IMAGE
    )
    policy = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["sandbox-runner"],
        backend_bindings={"sandbox-runner": binding},
    )
    cli = tmp_path / "docker"
    cli.write_text("#!/bin/sh\nexec sleep 30\n")
    cli.chmod(0o755)
    monkeypatch.setattr(process, "resolve_docker_bin", lambda _: str(cli))
    monkeypatch.setattr(
        process, "inspect_docker_image_id", lambda *a, **kw: (IMAGE_ID, None, False)
    )

    def make_adapter() -> ContainerResearchAdapter:
        return ContainerResearchAdapter(
            backend_name="sandbox-runner",
            binding=binding,
            policy=policy,
            state_root=tmp_path / "state",
            exchange_paths={req.attempt_id: staged},
        )

    first = make_adapter()
    monkeypatch.setattr(first, "_watch_container", lambda **kw: None)
    job = first.ensure_started(req)
    proc = first._procs[req.attempt_id]
    try:
        assert len(job.job_handle) <= 128
        recovered = make_adapter()
        record = recovered._read_record_by_handle(job.job_handle)
        assert record["pid"] == proc.pid
        assert record["start_marker"]
        assert process._has_host_handle(proc.pid, job.job_handle)
        monkeypatch.setattr(recovered, "_inspect_container_raw", lambda *_: ("absent", None, ""))
        assert recovered.status(job.job_handle).state == "launching"
        # Also recover a CLI spawned just before the PID update could be written.
        record.update(pid=None, start_marker=None, state="launching")
        recovered._write_record(record)
        assert recovered.status(job.job_handle).state == "launching"
        assert recovered._read_record_by_handle(job.job_handle)["pid"] == proc.pid

        def remove(cmd: list[str], **kwargs: object) -> BoundedSubprocessResult:
            assert cmd[1] == "rm"
            assert proc.poll() is not None
            return BoundedSubprocessResult(0, "", "", 1)

        monkeypatch.setattr(process, "run_subprocess_bounded", remove)
        assert recovered.cancel(job.job_handle).state == "cancelled"
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        cleanup_staged_exchange(staged.root)


def test_transport_counts_all_trials_before_cursor_and_sealing(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    req = _make_request(_init_repo(repo), trials=1, output_bytes=4096)
    staged = stage_research_exchange(
        tmp_path / "exchange", request=req, repo_root=repo, program_md="test", public_plan={}
    )
    binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL, executable="/bin/true"
    )
    policy = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["sandbox-runner"],
        require_isolated_for_untrusted=False,
        backend_bindings={"sandbox-runner": binding},
    )
    adapter = LocalProcessResearchAdapter(
        backend_name="sandbox-runner", binding=binding, policy=policy, state_root=tmp_path / "state"
    )
    handle = "local:budget"
    record = adapter._persist_launch_intent(
        request=req, request_sha=staged.request_sha, job_handle=handle, staged=staged
    )
    record["state"] = "succeeded"
    adapter._write_record(record)
    staged.events_path.write_bytes(b" " * 4097)
    with pytest.raises(ExchangeQuotaExceededError):
        adapter.events(handle)
    trials = [ExperimentTrial(trial_id=f"t{i}", seq=i, state="completed") for i in (1, 2)]
    _write_valid_out_dir(staged.out_dir, request_sha=staged.request_sha, trials=trials)
    with pytest.raises(ExchangeValidationError, match="hard trial cap"):
        adapter.events(handle, after_seq=1)
    with pytest.raises(ExchangeValidationError, match="hard trial cap"):
        adapter.collect_sealed(handle)
    assert not (Path(record["controller_store_dir"]) / "seal_manifest.json").exists()

    record["isolation_mode"] = "isolated_container"
    adapter._write_record(record)
    with pytest.raises(ResearchLookupUncertainError, match="isolation_mode"):
        adapter.status(handle)
    with pytest.raises(ResearchLookupUncertainError, match="isolation_mode"):
        adapter.cancel(handle)


@pytest.mark.parametrize("container", [False, True])
def test_unconfirmed_timeout_survives_restart_until_explicit_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, container: bool
) -> None:
    from forgecruise.research import process

    repo = tmp_path / "repo"
    req = _make_request(_init_repo(repo))
    staged = stage_research_exchange(
        tmp_path / "exchange", request=req, repo_root=repo, program_md="test", public_plan={}
    )
    binding = (
        ResearchBackendBinding(
            isolation_mode=ResearchIsolationMode.ISOLATED_CONTAINER, image_digest=PINNED_IMAGE
        )
        if container
        else ResearchBackendBinding(
            isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL, executable="/bin/true"
        )
    )
    policy = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["sandbox-runner"],
        require_isolated_for_untrusted=False,
        backend_bindings={"sandbox-runner": binding},
    )

    def reopen() -> LocalProcessResearchAdapter | ContainerResearchAdapter:
        return create_research_adapter(
            backend_name="sandbox-runner", policy=policy, state_root=tmp_path / "state"
        )

    adapter = reopen()
    handle = "test:timeout"
    record = adapter._persist_launch_intent(
        request=req,
        request_sha=staged.request_sha,
        job_handle=handle,
        staged=staged,
        extra={"container_name": "test-timeout", "pid": 99999999},
    )
    record["state"] = "running"
    adapter._write_record(record)

    attempts = []

    def fail(job_handle: str, *, reason: str) -> None:
        attempts.append(job_handle)
        assert reopen().status(job_handle).state == "running"
        raise ResearchCancelError("cannot confirm")

    monkeypatch.setattr(adapter, "cancel", fail)
    adapter._cancel_on_timeout(handle)
    assert attempts == [handle] * 3
    recovered = reopen()
    assert recovered.status(handle).state == "running"
    assert recovered.status(handle).finished_at is None
    with pytest.raises(ResearchBackendError, match="cancellation was unconfirmed"):
        recovered.collect_sealed(handle)
    monkeypatch.setattr(process, "_scan_proc_for_handle", lambda _: ([], True))
    if isinstance(recovered, ContainerResearchAdapter):
        monkeypatch.setattr(process, "resolve_docker_bin", lambda _: "/usr/bin/docker")
        monkeypatch.setattr(
            process,
            "run_subprocess_bounded",
            lambda *a, **kw: BoundedSubprocessResult(0, "", "", 1),
        )
        monkeypatch.setattr(recovered, "_inspect_container_raw", lambda *a: ("absent", None, ""))
    assert recovered.cancel(handle).state == "cancelled"
    assert reopen().status(handle).state == "cancelled"


def test_nonlinux_cancellation_requires_group_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    import signal

    from forgecruise.research import process

    signals = []

    def killpg(pgid: int, sig: int) -> None:
        assert pgid == 12345
        signals.append(sig)

    monkeypatch.setattr(process.sys, "platform", "darwin")
    monkeypatch.setattr(process.os, "killpg", killpg)
    with pytest.raises(ResearchCancelError, match="Failed to confirm"):
        process._stop_host_processes({"pid": 12345, "job_handle": "test:group"}, 0)
    assert signals == [0, signal.SIGTERM, 0, signal.SIGKILL, 0]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux subreaper")
def test_slow_subreaper_is_never_killed_to_claim_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import signal

    from forgecruise.research import process

    signals = []
    monkeypatch.setattr(process, "_scan_proc_for_handle", lambda _: ([12345, 12346], True))
    monkeypatch.setattr(process, "_is_pid_matching_alive", lambda *args: True)
    monkeypatch.setattr(process.os, "pidfd_open", lambda pid: os.open(os.devnull, os.O_RDONLY))
    monkeypatch.setattr(process.signal, "pidfd_send_signal", lambda fd, sig: signals.append(sig))
    ticks = iter([0, 10])
    monkeypatch.setattr(process.time, "monotonic", lambda: next(ticks))
    record = {"pid": 12345, "job_handle": "local:slow", "isolation_mode": "trusted_local"}
    with pytest.raises(ResearchCancelError, match="Failed to confirm"):
        process._stop_host_processes(record, 0)
    assert signals == [signal.SIGTERM]
