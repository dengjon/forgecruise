"""Deterministic concurrency, exclusivity, and per-branch Merge Queue integration tests."""

from __future__ import annotations

import contextlib
import subprocess
import threading
import time
from pathlib import Path

from forgecruise.config import (
    HandoffMode,
    MergeFreshnessPolicy,
    PathOverlapPolicy,
    ProjectConfig,
    WorkerRole,
    load_config,
    specs_root_path,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.handoff import GitStateChannel
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CodingRequest,
    CodingResult,
    CommandExecutionResult,
    FindingSeverity,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    Lesson,
    NeedsHumanGate,
    ReviewRequest,
    ReviewResult,
    RunPhase,
    RunRecord,
    RunStage,
    SpecKind,
    SpecStatus,
    StepKind,
    utc_now_iso,
)
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario
from forgecruise.specs import FilesystemSpecStore, compute_spec_sha
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _create_branch(repo: Path, branch: str) -> None:
    _git(repo, "branch", branch)


def _commit_files_on_branch(repo: Path, branch: str, files: dict[str, str], message: str) -> str:
    prev = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _git(repo, "checkout", branch)
    try:
        for rel, content in files.items():
            dest = repo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
        _git(repo, "add", *files.keys())
        _git(repo, "commit", "-m", message)
        return _git(repo, "rev-parse", "HEAD")
    finally:
        _git(repo, "checkout", prev)


def _build_engine(
    repo: Path,
    store: RuntimeStore,
    *,
    config: ProjectConfig | None = None,
    runner: MockRunner | None = None,
    sandbox: GitWorktreeSandbox | None = None,
    host: LocalGitAdapter | None = None,
) -> tuple[WorkflowEngine, FilesystemSpecStore, GitWorktreeSandbox, LocalGitAdapter]:
    cfg = config or load_config(repo)
    spec_store = FilesystemSpecStore(specs_root_path(repo, cfg), repo_root=repo)
    resolved_sandbox = sandbox or GitWorktreeSandbox(
        repo,
        protected_paths=cfg.protected_paths,
        prepend_worktree_pythonpath=True,
    )
    resolved_host = host or LocalGitAdapter(repo, store)
    resolved_runner = runner or MockRunner()
    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=resolved_sandbox,
        runner=resolved_runner,
        host=resolved_host,
    )
    return engine, spec_store, resolved_sandbox, resolved_host


def test_two_independent_specs_execute_concurrently_and_merge_same_branch(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Two independent ready Specs truly run `run_coding` in parallel and merge cleanly."""
    _create_branch(temp_repo, "feat/parallel")

    barrier = threading.Barrier(2, timeout=10.0)
    entered_threads: set[str] = set()
    entered_lock = threading.Lock()

    class BarrierRunner(MockRunner):
        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
            with entered_lock:
                entered_threads.add(threading.current_thread().name)
            # Deadlocks (BrokenBarrierError) if WorkflowEngine.tick() executes sequentially
            barrier.wait()
            return super().run_coding(request, lessons)

    runner = BarrierRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/mod_a.py": "VALUE_A = 1\n"},
            ),
            "FIX-002": MockScenario(
                initial_files={"app/mod_b.py": "VALUE_B = 2\n"},
            ),
        }
    )
    cfg = load_config(temp_repo).model_copy(
        update={
            "max_concurrent_runs": 2,
            "default_verify_cmd": "pytest -q",
        }
    )
    engine, spec_store, sandbox, host = _build_engine(
        temp_repo,
        runtime_store,
        config=cfg,
        runner=runner,
    )
    # Legacy separate sandbox/host constructors must automatically share unified repo_locks
    assert engine.repo_locks is sandbox.repo_locks
    assert engine.repo_locks is host.repo_locks

    spec_a = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="parallel-a",
        title="Parallel module A",
        target_branch="feat/parallel",
        allowed_paths=["app/mod_a.py"],
    )
    spec_b = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="parallel-b",
        title="Parallel module B",
        target_branch="feat/parallel",
        allowed_paths=["app/mod_b.py"],
    )
    spec_store.mark_ready(spec_a.id)
    spec_store.mark_ready(spec_b.id)

    runs = engine.tick()
    assert len(runs) == 2
    assert {run.spec_id for run in runs} == {spec_a.id, spec_b.id}
    assert all(run.phase == RunPhase.MERGED for run in runs)
    assert len(entered_threads) == 2

    # Both disjoint files must exist intact at the tip of feat/parallel
    assert "VALUE_A = 1" in _git(temp_repo, "show", "feat/parallel:app/mod_a.py")
    assert "VALUE_B = 2" in _git(temp_repo, "show", "feat/parallel:app/mod_b.py")
    assert spec_store.get_spec(spec_a.id).archived is True
    assert spec_store.get_spec(spec_b.id).archived is True


def test_cross_spec_semantic_conflict_caught_by_trial_merge_verify_and_autofixed(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Per-branch Merge Queue catches cross-Spec semantic breakage and drives clean Auto-Fix."""
    _create_branch(temp_repo, "feat/semantic")
    _commit_files_on_branch(
        temp_repo,
        "feat/semantic",
        {
            "app/lib.py": "def compute(x: int) -> int:\n    return x + 1\n",
            "tests/test_semantic.py": (
                "import inspect\n"
                "from app import lib\n\n\n"
                "def test_lib_and_caller() -> None:\n"
                "    sig = inspect.signature(lib.compute)\n"
                "    if len(sig.parameters) == 1:\n"
                "        assert lib.compute(5) == 6\n"
                "    else:\n"
                "        assert lib.compute(5, 2) == 10\n"
                "    try:\n"
                "        from app import caller\n"
                "    except ImportError:\n"
                "        return\n"
                "    expected = 6 if len(sig.parameters) == 1 else 10\n"
                "    assert caller.run() == expected\n"
            ),
        },
        "chore: seed semantic contract",
    )

    coding_barrier = threading.Barrier(2, timeout=10.0)
    spec_a_merged = threading.Event()
    spec_b_review_requests: list[ReviewRequest] = []
    spec_b_autofix_requests: list[CodingRequest] = []

    class SemanticRaceRunner(MockRunner):
        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
            if not request.is_autofix:
                coding_barrier.wait()
            else:
                spec_b_autofix_requests.append(request)
            return super().run_coding(request, lessons)

        def run_review(self, request: ReviewRequest) -> ReviewResult:
            if request.spec.id == "FIX-002":
                spec_b_review_requests.append(request)
            return super().run_review(request)

    class OrderedMergeHost(LocalGitAdapter):
        def merge_pull_request(self, **kwargs):  # type: ignore[no-untyped-def]
            sha = super().merge_pull_request(**kwargs)
            pr = self.store.get_local_pr(pr_number=kwargs["pr_number"])
            if pr is not None and pr.branch_name.startswith("fc/FIX-001-"):
                spec_a_merged.set()
            return sha

    class OrderedVerifySandbox(GitWorktreeSandbox):
        def run_verify(self, worktree_path: Path, verify_cmd: str) -> CommandExecutionResult:
            result = super().run_verify(worktree_path, verify_cmd)
            # Hold FIX-002 after its local round-0 verify passes until FIX-001 merges,
            # guaranteeing FIX-002 hits the Merge Queue drift path deterministically.
            if worktree_path.name == "FIX-002" and not spec_a_merged.is_set():
                assert spec_a_merged.wait(timeout=15.0), "Timed out waiting for FIX-001 merge"
            return result

    runner = SemanticRaceRunner(
        {
            "FIX-001": MockScenario(
                initial_files={
                    "app/lib.py": (
                        "def compute(x: int, factor: int) -> int:\n    return x * factor\n"
                    )
                }
            ),
            "FIX-002": MockScenario(
                initial_files={
                    "app/caller.py": (
                        "from app.lib import compute\n\ndef run() -> int:\n    return compute(5)\n"
                    )
                },
                autofix_files_by_round={
                    1: {
                        "app/caller.py": (
                            "from app.lib import compute\n\n"
                            "def run() -> int:\n    return compute(5, 2)\n"
                        )
                    }
                },
            ),
        }
    )

    cfg = load_config(temp_repo).model_copy(
        update={
            "max_concurrent_runs": 2,
            "max_autofix_rounds": 2,
            "merge_freshness_policy": MergeFreshnessPolicy.TRIAL_MERGE_VERIFY,
            "default_verify_cmd": "pytest -q tests/test_semantic.py",
        }
    )
    sandbox = OrderedVerifySandbox(
        temp_repo,
        protected_paths=cfg.protected_paths,
        prepend_worktree_pythonpath=True,
    )
    host = OrderedMergeHost(temp_repo, runtime_store)
    engine, spec_store, _, _ = _build_engine(
        temp_repo,
        runtime_store,
        config=cfg,
        runner=runner,
        sandbox=sandbox,
        host=host,
    )

    spec_a = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="change-compute-sig",
        title="Require factor parameter on compute()",
        target_branch="feat/semantic",
        allowed_paths=["app/lib.py"],
    )
    spec_b = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="add-caller",
        title="Add caller module invoking compute()",
        target_branch="feat/semantic",
        allowed_paths=["app/caller.py"],
    )
    spec_store.mark_ready(spec_a.id)
    spec_store.mark_ready(spec_b.id)

    runs = engine.tick()
    by_spec = {run.spec_id: run for run in runs}
    assert set(by_spec) == {spec_a.id, spec_b.id}
    assert by_spec[spec_a.id].phase == RunPhase.MERGED
    assert by_spec[spec_b.id].phase == RunPhase.MERGED
    assert by_spec[spec_b.id].autofix_round == 1

    # FIX-002 must have received the trial-merge TypeError diagnostic in Auto-Fix Round 1
    assert len(spec_b_autofix_requests) == 1
    assert "TypeError" in spec_b_autofix_requests[0].verify_failure_output

    # Frozen-delta review in Round 1 must NOT include sibling FIX-001's app/lib.py
    round_1_reviews = [req for req in spec_b_review_requests if req.round_num == 1]
    assert len(round_1_reviews) == 1
    assert round_1_reviews[0].delta_changed_files == ["app/caller.py"]
    assert "app/lib.py" not in round_1_reviews[0].changed_files

    # Events must include run.merge_queued and run.merge_reverified (passed=False caught drift)
    events = runtime_store.list_events(limit=200)
    b_events = [ev for ev in events if ev.spec_id == spec_b.id]
    assert any(
        ev.event_type == "run.merge_queued" and ev.payload.get("target_branch") == "feat/semantic"
        for ev in b_events
    )
    assert any(
        ev.event_type == "run.merge_reverified"
        and ev.payload.get("target_branch") == "feat/semantic"
        and ev.payload.get("passed") is False
        for ev in b_events
    )

    # Final merged state on feat/semantic passes pytest cleanly
    assert "compute(5, 2)" in _git(temp_repo, "show", "feat/semantic:app/caller.py")
    assert "factor: int" in _git(temp_repo, "show", "feat/semantic:app/lib.py")


def test_path_overlap_policy_defer_vs_allow_and_explicit_bypass(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """`defer` fills free slots with disjoint Specs; `allow` and explicit `spec_id` bypass it."""
    _create_branch(temp_repo, "feat/overlap")
    _create_branch(temp_repo, "feat/other")

    cfg_defer = load_config(temp_repo).model_copy(
        update={
            "max_concurrent_runs": 2,
            "path_overlap_policy": PathOverlapPolicy.DEFER,
        }
    )
    engine_defer, spec_store, _, _ = _build_engine(temp_repo, runtime_store, config=cfg_defer)

    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="shared-1",
        title="Edit shared module 1",
        target_branch="feat/overlap",
        allowed_paths=["app/shared.py"],
    )
    s2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="shared-2",
        title="Edit shared module 2",
        target_branch="feat/overlap",
        allowed_paths=["app/"],
    )
    s3 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="disjoint-3",
        title="Edit disjoint module",
        target_branch="feat/overlap",
        allowed_paths=["docs/"],
    )
    s4 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="other-branch-4",
        title="Same path on different branch",
        target_branch="feat/other",
        allowed_paths=["app/shared.py"],
    )
    for spec in (s1, s2, s3, s4):
        spec_store.mark_ready(spec.id)

    # Under DEFER: FIX-001 selected, FIX-002 deferred (overlaps FIX-001), FIX-003 fills slot 2
    selected, deferred = engine_defer.select_dispatchable_specs(max_slots=2)
    assert [spec.id for spec in selected] == [s1.id, s3.id]
    assert [spec_id for spec_id, _reason in deferred] == [s2.id]
    assert s1.id in deferred[0][1]

    # Different branch (s4) does NOT conflict with s1 even with identical allowed_paths
    assert engine_defer.find_path_overlap_conflict(s4, [s1]) is None

    # Explicit spec_id bypasses path_overlap_policy=defer even when s1 is in-flight
    explicit_sel, explicit_def = engine_defer.select_dispatchable_specs(
        max_slots=1,
        spec_id=s2.id,
        in_flight_specs=[s1],
    )
    assert [spec.id for spec in explicit_sel] == [s2.id]
    assert explicit_def == []

    # Under ALLOW: s1 and s2 are both selected in the same wave
    cfg_allow = cfg_defer.model_copy(update={"path_overlap_policy": PathOverlapPolicy.ALLOW})
    engine_allow, _, _, _ = _build_engine(temp_repo, runtime_store, config=cfg_allow)
    selected_allow, deferred_allow = engine_allow.select_dispatchable_specs(max_slots=2)
    assert [spec.id for spec in selected_allow] == [s1.id, s2.id]
    assert deferred_allow == []


def test_bidirectional_promotion_branch_exclusivity(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Promotion Specs and member Specs targeting `promote_from` are mutually exclusive."""
    _create_branch(temp_repo, "feat/release-x")
    _create_branch(temp_repo, "feat/independent")
    _create_branch(temp_repo, "release/v1")
    _commit_files_on_branch(
        temp_repo,
        "feat/release-x",
        {"app/existing.py": "READY = True\n"},
        "feat: seed release-x commit",
    )

    cfg = load_config(temp_repo).model_copy(update={"max_concurrent_runs": 3})
    engine, spec_store, _, _ = _build_engine(temp_repo, runtime_store, config=cfg)

    member = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="member-work",
        title="Member work on release-x",
        target_branch="feat/release-x",
        allowed_paths=["app/member.py"],
    )
    promo_1 = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-release-x",
        title="Promote release-x to main",
        target_branch="main",
        promote_from="feat/release-x",
        wait_for_branch_specs=False,
    )
    promo_2 = promo_1.model_copy(
        update={
            "id": "PROMOTE-002",
            "slug": "promote-release-x-v1",
            "title": "Promote release-x to release/v1",
            "target_branch": "release/v1",
            "status": SpecStatus.READY,
        }
    )
    independent = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="independent-work",
        title="Independent branch work",
        target_branch="feat/independent",
        allowed_paths=["app/indep.py"],
    )
    for spec in (member, promo_1, independent):
        spec_store.mark_ready(spec.id)

    # Direct helper checks in both directions (including two promotions sharing promote_from)
    assert engine.has_branch_promotion_conflict(promo_1, [member]) is True
    assert engine.has_branch_promotion_conflict(member, [promo_1]) is True
    assert engine.has_branch_promotion_conflict(promo_2, [promo_1]) is True
    assert engine.has_branch_promotion_conflict(independent, [promo_1]) is False

    # Same-wave selection: FIX-001 (member) + FIX-002 (independent) selected;
    # PROMOTE-001 deferred due to active member on feat/release-x
    selected, deferred = engine.select_dispatchable_specs(max_slots=4)
    assert [spec.id for spec in selected] == [member.id, independent.id]
    assert {spec_id for spec_id, _ in deferred} == {promo_1.id}

    # Reverse direction: when promo_1 is in-flight, member is deferred EVEN with explicit spec_id
    sel_rev, def_rev = engine.select_dispatchable_specs(
        max_slots=2,
        spec_id=member.id,
        in_flight_specs=[promo_1],
    )
    assert sel_rev == []
    assert [spec_id for spec_id, _ in def_rev] == [member.id]


def test_resource_semaphores_bound_verify_and_agent_concurrency(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """`max_concurrent_verify=1` and `max_concurrent_agent_calls=2` strictly cap peak usage."""
    _create_branch(temp_repo, "feat/semaphores")

    coding_lock = threading.Lock()
    active_coding = 0
    peak_coding = 0
    coding_barrier = threading.Barrier(2, timeout=10.0)
    coding_barrier_used = False

    class InstrumentedRunner(MockRunner):
        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
            nonlocal active_coding, peak_coding, coding_barrier_used
            with coding_lock:
                active_coding += 1
                peak_coding = max(peak_coding, active_coding)
                should_wait = not coding_barrier_used
            try:
                if should_wait:
                    with contextlib.suppress(threading.BrokenBarrierError):
                        coding_barrier.wait()
                    with coding_lock:
                        coding_barrier_used = True
                time.sleep(0.08)
                return super().run_coding(request, lessons)
            finally:
                with coding_lock:
                    active_coding -= 1

    # Track true inside-semaphore verify concurrency via a lock-protected counter file
    counter_file = temp_repo / ".forgecruise" / "verify_active.txt"
    peak_file = temp_repo / ".forgecruise" / "verify_peak.txt"
    counter_file.parent.mkdir(parents=True, exist_ok=True)
    verify_script = (
        'python3 -c "'
        "import fcntl, pathlib, time; "
        f"lock = open({str(counter_file)!r} + '.lock', 'w'); "
        f"cf = pathlib.Path({str(counter_file)!r}); "
        f"pf = pathlib.Path({str(peak_file)!r}); "
        "fcntl.flock(lock, fcntl.LOCK_EX); "
        "cur = int(cf.read_text()) if cf.exists() else 0; "
        "cur += 1; cf.write_text(str(cur)); "
        "pk = int(pf.read_text()) if pf.exists() else 0; "
        "pf.write_text(str(max(pk, cur))); "
        "fcntl.flock(lock, fcntl.LOCK_UN); "
        "time.sleep(0.08); "
        "fcntl.flock(lock, fcntl.LOCK_EX); "
        "cur = int(cf.read_text()) - 1; cf.write_text(str(cur)); "
        "fcntl.flock(lock, fcntl.LOCK_UN); "
        'lock.close()"'
    )

    cfg = load_config(temp_repo).model_copy(
        update={
            "max_concurrent_runs": 3,
            "max_concurrent_verify": 1,
            "max_concurrent_agent_calls": 2,
            "default_verify_cmd": verify_script,
            "merge_freshness_policy": MergeFreshnessPolicy.MERGE_IF_CLEAN,
        }
    )
    runner = InstrumentedRunner()
    engine, spec_store, sandbox, _ = _build_engine(
        temp_repo,
        runtime_store,
        config=cfg,
        runner=runner,
    )
    assert sandbox.verify_semaphore is not None
    assert engine.review_orchestrator.agent_call_semaphore is not None

    specs = [
        spec_store.create_spec(
            kind=SpecKind.FIX,
            slug=f"sem-{idx}",
            title=f"Semaphore bounded spec {idx}",
            target_branch="feat/semaphores",
            allowed_paths=[f"app/sem_{idx}.py"],
        )
        for idx in range(1, 4)
    ]
    for spec in specs:
        spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 3
    assert all(run.phase == RunPhase.MERGED for run in runs)

    # Coding concurrency reached 2 (proven by Barrier(2)) and strictly never exceeded 2
    assert peak_coding == 2
    # Verify concurrency strictly never exceeded 1
    assert peak_file.exists()
    assert int(peak_file.read_text().strip()) == 1


def test_reconcile_interrupted_runs_cleans_orphaned_pre_pr_worktree_without_path(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Startup recovery removes orphaned deterministic worktree when `worktree_path is None`."""
    _create_branch(temp_repo, "feat/recovery")
    engine, spec_store, sandbox, _ = _build_engine(temp_repo, runtime_store)

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="orphan-wt",
        title="Interrupted before persisting worktree_path",
        target_branch="feat/recovery",
        allowed_paths=["app/orphan.py"],
    )
    spec_store.mark_ready(spec.id)

    # Simulate process crash after `prepare_worktree()` created the worktree on disk
    # but BEFORE `store.update_run(worktree_path=...)` persisted it.
    orphan_path, _base_sha = sandbox.prepare_worktree(
        spec.id, f"fc/{spec.id}-{spec.slug}", "feat/recovery"
    )
    assert orphan_path == sandbox.worktree_path_for(spec.id)
    assert orphan_path.exists()

    interrupted = RunRecord(
        id="run-001",
        spec_id=spec.id,
        phase=RunPhase.CODING,
        branch_name=f"fc/{spec.id}-{spec.slug}",
        target_branch="feat/recovery",
        worktree_path=None,
        pr_number=None,
    )
    runtime_store.create_run(interrupted)

    recovered = engine.reconcile_interrupted_runs()
    assert len(recovered) == 1
    assert recovered[0].phase == RunPhase.ABORTED
    assert not orphan_path.exists()
    assert spec_store.get_spec(spec.id).status == SpecStatus.READY


def test_stop_event_halts_before_autofix_round_without_new_agent_turn(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Setting `stop_event` pauses cleanly at Gate #3 instead of starting a new Auto-Fix turn."""
    _create_branch(temp_repo, "feat/stop-check")
    stop_event = threading.Event()

    class StopOnReviewRunner(MockRunner):
        def run_review(self, request: ReviewRequest) -> ReviewResult:
            # Signal graceful shutdown during Round 0 review
            stop_event.set()
            return super().run_review(request)

    runner = StopOnReviewRunner(
        {
            "FIX-001": MockScenario(
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            title="Needs autofix",
                            file_path="app/fc_fix_001.py",
                            line=1,
                        )
                    ]
                }
            )
        }
    )
    engine, spec_store, _, _ = _build_engine(temp_repo, runtime_store, runner=runner)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="graceful-stop",
        title="Graceful stop before autofix",
        target_branch="feat/stop-check",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    claimed = engine.claim_spec_run(spec)
    assert claimed is not None
    run_record, active_lessons = claimed
    finished = engine.run_claimed_spec(
        spec,
        run_record,
        active_lessons,
        stop_event=stop_event,
    )
    assert finished.phase == RunPhase.NEEDS_HUMAN
    assert finished.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "graceful shutdown" in finished.status_reason.lower()
    # Only the initial Round 0 coding call executed; zero Auto-Fix coding turns launched
    assert len(runner.coding_calls) == 1
    detail = runtime_store.get_run_detail(finished.id)
    assert detail is not None
    assert not any(step.kind == StepKind.AUTOFIX for step in detail.steps)


def test_stop_event_halts_before_coding_timeout_continuation(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Setting `stop_event` during a timed-out coding turn halts before continuation."""
    _create_branch(temp_repo, "feat/stop-cont")
    stop_event = threading.Event()

    class StopOnTimeoutRunner(MockRunner):
        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
            stop_event.set()
            return super().run_coding(request, lessons)

    runner = StopOnTimeoutRunner(
        {
            "FIX-001": MockScenario(
                coding_timeouts_before_success=1,
                coding_timeout_writes_progress=True,
            )
        }
    )
    cfg = load_config(temp_repo).model_copy(update={"max_coding_continuations": 2})
    engine, spec_store, _, _ = _build_engine(temp_repo, runtime_store, config=cfg, runner=runner)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="stop-before-cont",
        title="Stop before continuation",
        target_branch="feat/stop-cont",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    claimed = engine.claim_spec_run(spec)
    assert claimed is not None
    run_record, active_lessons = claimed
    finished = engine.run_claimed_spec(
        spec,
        run_record,
        active_lessons,
        stop_event=stop_event,
    )
    assert finished.phase == RunPhase.NEEDS_HUMAN
    assert finished.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "graceful shutdown" in finished.status_reason.lower()
    # Only the initial attempt ran; continuation attempt 1 was never launched
    assert len(runner.coding_calls) == 1


def test_merge_freshness_merge_if_clean_and_drift_text_conflict_gate(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """`merge_if_clean` skips trial-merge verify; drifted text conflicts pause at Gate #3."""
    _create_branch(temp_repo, "feat/clean-drift")
    _commit_files_on_branch(
        temp_repo,
        "feat/clean-drift",
        {"app/shared.py": "VALUE = 1\n"},
        "chore: seed shared file",
    )

    trial_merge_calls = 0

    class DriftInjectingSandbox(GitWorktreeSandbox):
        def __init__(self, *args, advance_files: dict[str, str], **kwargs) -> None:  # type: ignore[no-untyped-def]
            super().__init__(*args, **kwargs)
            self._advance_files = advance_files
            self._advanced = False

        def resolve_branch_sha(self, branch: str) -> str:
            if branch == "feat/clean-drift" and not self._advanced:
                self._advanced = True
                _commit_files_on_branch(
                    temp_repo,
                    "feat/clean-drift",
                    self._advance_files,
                    "feat: sibling advance target branch",
                )
            return super().resolve_branch_sha(branch)

        def run_verify_with_trial_merge(
            self, worktree_path: Path, target_branch: str, verify_cmd: str
        ) -> CommandExecutionResult:
            nonlocal trial_merge_calls
            trial_merge_calls += 1
            return super().run_verify_with_trial_merge(worktree_path, target_branch, verify_cmd)

    # 1. Clean disjoint drift under MERGE_IF_CLEAN skips trial_merge_verify and lands
    cfg_clean = load_config(temp_repo).model_copy(
        update={
            "merge_freshness_policy": MergeFreshnessPolicy.MERGE_IF_CLEAN,
            "default_verify_cmd": "pytest -q",
        }
    )
    sandbox_clean = DriftInjectingSandbox(
        temp_repo,
        protected_paths=cfg_clean.protected_paths,
        prepend_worktree_pythonpath=True,
        advance_files={"app/sibling_clean.py": "SIBLING = True\n"},
    )
    runner_clean = MockRunner(
        {"FIX-001": MockScenario(initial_files={"app/mine.py": "MINE = True\n"})}
    )
    engine_clean, spec_store, _, _ = _build_engine(
        temp_repo,
        runtime_store,
        config=cfg_clean,
        runner=runner_clean,
        sandbox=sandbox_clean,
    )
    spec_1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="clean-drift-spec",
        title="Clean drift merge_if_clean",
        target_branch="feat/clean-drift",
        allowed_paths=["app/mine.py"],
    )
    spec_store.mark_ready(spec_1.id)

    runs_1 = engine_clean.tick()
    assert len(runs_1) == 1
    assert runs_1[0].phase == RunPhase.MERGED
    assert trial_merge_calls == 0

    # 2. Text conflict on target branch drift pauses at Gate #3 when auto_resolve_conflicts=False
    cfg_trial = load_config(temp_repo).model_copy(
        update={
            "merge_freshness_policy": MergeFreshnessPolicy.TRIAL_MERGE_VERIFY,
            "auto_resolve_conflicts": False,
            "default_verify_cmd": "pytest -q",
        }
    )
    sandbox_conflict = DriftInjectingSandbox(
        temp_repo,
        protected_paths=cfg_trial.protected_paths,
        prepend_worktree_pythonpath=True,
        advance_files={"app/shared.py": "VALUE = 999  # sibling edit\n"},
    )
    runner_conflict = MockRunner(
        {"FIX-002": MockScenario(initial_files={"app/shared.py": "VALUE = 2  # spec edit\n"})}
    )
    engine_conflict, _, _, _ = _build_engine(
        temp_repo,
        runtime_store,
        config=cfg_trial,
        runner=runner_conflict,
        sandbox=sandbox_conflict,
    )
    spec_2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="conflict-drift-spec",
        title="Conflicting drift pauses cleanly",
        target_branch="feat/clean-drift",
        allowed_paths=["app/shared.py"],
    )
    spec_store.mark_ready(spec_2.id)

    runs_2 = engine_conflict.tick()
    assert len(runs_2) == 1
    assert runs_2[0].phase == RunPhase.NEEDS_HUMAN
    assert runs_2[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "app/shared.py" in runs_2[0].status_reason
    assert trial_merge_calls == 0


def test_claim_resumes_pre_pr_needs_human_on_fresh_ready_for_converge_handoff(
    tmp_path: Path, temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Pre-PR NEEDS_HUMAN pauses resume via READY_FOR_CONVERGE handoff unless head_sha matches."""
    bare_origin = tmp_path / "bare-origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare_origin))
    _git(temp_repo, "remote", "add", "origin", str(bare_origin))
    _git(temp_repo, "push", "-u", "origin", "main")
    _create_branch(temp_repo, "feat/handoff-resume")
    _git(temp_repo, "push", "-u", "origin", "feat/handoff-resume")

    cfg = load_config(temp_repo).model_copy(
        update={
            "handoff_mode": HandoffMode.GIT_STATE,
            "worker_role": WorkerRole.CONVERGE,
            "default_verify_cmd": "pytest -q",
        }
    )
    channel = GitStateChannel(temp_repo, single_repo=True)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=cfg.protected_paths,
        prepend_worktree_pythonpath=True,
    )
    host = LocalGitAdapter(temp_repo, runtime_store)
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=MockRunner(),
        host=host,
        handoff_channel=channel,
    )

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="pre-pr-handoff-resume",
        title="Resume pre-PR pause from fc/state",
        target_branch="feat/handoff-resume",
        allowed_paths=["app/resume.py"],
    )
    spec = spec_store.mark_ready(spec.id)
    branch_name = f"fc/{spec.id}-{spec.slug}"
    _create_branch(temp_repo, branch_name)
    new_head_sha = _commit_files_on_branch(
        temp_repo,
        branch_name,
        {"app/resume.py": "RESUMED = True\n"},
        "feat: dispatch updated branch",
    )
    _git(temp_repo, "push", "-u", "origin", branch_name)

    # 1. Pre-PR pause with pr_number=None and same head_sha must NOT resume
    paused_same = RunRecord(
        id=runtime_store.next_run_id(),
        spec_id=spec.id,
        phase=RunPhase.NEEDS_HUMAN,
        stage=RunStage.CONVERGE,
        branch_name=branch_name,
        target_branch=spec.target_branch,
        pr_number=None,
        head_sha=new_head_sha,
        needs_human_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
        status_reason="Paused pre-PR on same head.",
    )
    runtime_store.create_run(paused_same)
    channel.publish_envelope(
        HandoffEnvelope(
            project_id=cfg.project_name,
            spec_id=spec.id,
            spec_sha=compute_spec_sha(spec),
            executor_host="host-dispatch",
            stage=HandoffStage.DISPATCH,
            state=HandoffState.READY_FOR_CONVERGE,
            branch_name=branch_name,
            head_sha=new_head_sha,
        )
    )
    selected_same, _ = engine.select_dispatchable_specs(
        max_slots=1, worker_role=WorkerRole.CONVERGE
    )
    assert selected_same == []
    assert engine.claim_spec_run(spec, stage=RunStage.CONVERGE) is None

    # 2. Pre-PR pause with pr_number=None and stale head_sha MUST be claimable
    paused_stale_head = RunRecord(
        id=runtime_store.next_run_id(),
        spec_id=spec.id,
        phase=RunPhase.NEEDS_HUMAN,
        stage=RunStage.CONVERGE,
        branch_name=branch_name,
        target_branch=spec.target_branch,
        pr_number=None,
        head_sha="0" * 40,
        needs_human_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
        status_reason="Paused pre-PR on older head.",
    )
    runtime_store.create_run(paused_stale_head)
    selected_stale, _ = engine.select_dispatchable_specs(
        max_slots=1, worker_role=WorkerRole.CONVERGE
    )
    assert [item.id for item in selected_stale] == [spec.id]
    stale_claim = engine.claim_spec_run(spec, stage=RunStage.CONVERGE)
    assert stale_claim is not None
    runtime_store.update_run(
        stale_claim[0].model_copy(update={"phase": RunPhase.ABORTED, "finished_at": utc_now_iso()})
    )

    # 3. Pre-PR pause with pr_number=None and head_sha=None MUST be selectable, claimable, and run
    paused_no_head = RunRecord(
        id=runtime_store.next_run_id(),
        spec_id=spec.id,
        phase=RunPhase.NEEDS_HUMAN,
        stage=RunStage.CONVERGE,
        branch_name=branch_name,
        target_branch=spec.target_branch,
        pr_number=None,
        head_sha=None,
        needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
        status_reason="Paused pre-PR before head_sha recorded.",
    )
    runtime_store.create_run(paused_no_head)
    selected, _ = engine.select_dispatchable_specs(max_slots=1, worker_role=WorkerRole.CONVERGE)
    assert [item.id for item in selected] == [spec.id]
    runs = engine.tick(worker_role=WorkerRole.CONVERGE)
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED


def test_claim_resumes_cleared_fc_state_after_completed_dispatch_under_worker_role_all(
    tmp_path: Path, temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Cleared fc/state after a finished DISPATCH run re-claims under WorkerRole.ALL."""
    bare_origin = tmp_path / "bare-origin-all.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare_origin))
    _git(temp_repo, "remote", "add", "origin", str(bare_origin))
    _git(temp_repo, "push", "-u", "origin", "main")
    _create_branch(temp_repo, "feat/cleared-state")
    _git(temp_repo, "push", "-u", "origin", "feat/cleared-state")

    cfg = load_config(temp_repo).model_copy(
        update={
            "handoff_mode": HandoffMode.GIT_STATE,
            "worker_role": WorkerRole.ALL,
            "default_verify_cmd": "pytest -q",
        }
    )
    channel = GitStateChannel(temp_repo, single_repo=True)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=cfg.protected_paths,
        prepend_worktree_pythonpath=True,
    )
    host = LocalGitAdapter(temp_repo, runtime_store)
    runner = MockRunner(
        {"FIX-001": MockScenario(initial_files={"app/reclaimed.py": "RECLAIMED = True\n"})}
    )
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=host,
        handoff_channel=channel,
    )

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="cleared-dispatch-all",
        title="Re-execute cleared dispatch under role all",
        target_branch="feat/cleared-state",
        allowed_paths=["app/reclaimed.py"],
    )
    spec_store.mark_ready(spec.id)

    # Simulate a completed DISPATCH run (`RunPhase.HANDED_OFF`) whose fc/state was cleared
    finished_dispatch = RunRecord(
        id=runtime_store.next_run_id(),
        spec_id=spec.id,
        phase=RunPhase.HANDED_OFF,
        stage=RunStage.DISPATCH,
        branch_name=f"fc/{spec.id}-{spec.slug}",
        target_branch=spec.target_branch,
        status_reason="Dispatched and handed off to Converge.",
        finished_at=utc_now_iso(),
    )
    runtime_store.create_run(finished_dispatch)

    selected, _ = engine.select_dispatchable_specs(max_slots=1, worker_role=WorkerRole.ALL)
    assert [item.id for item in selected] == [spec.id]
    runs = engine.tick(worker_role=WorkerRole.ALL)
    assert len(runs) == 1
    assert runs[0].stage == RunStage.FULL
    assert runs[0].phase == RunPhase.MERGED


def test_exhausted_transient_verify_failure_bypasses_autofix_while_sibling_merges(
    tmp_path: Path, temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Exhausted transient failure skips Auto-Fix/stagnation while sibling run merges cleanly."""
    _create_branch(temp_repo, "feat/transient-a")
    _create_branch(temp_repo, "feat/transient-b")

    autofix_calls: list[str] = []

    class TrackingRunner(MockRunner):
        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
            if request.is_autofix:
                autofix_calls.append(request.spec.id)
            return super().run_coding(request, lessons)

    attempt_counter = tmp_path / "transient_attempts.txt"
    transient_script = tmp_path / "transient_verify.py"
    transient_script.write_text(
        (
            "import pathlib, sys, time\n"
            f"p = pathlib.Path({str(attempt_counter)!r})\n"
            "n = int(p.read_text()) + 1 if p.exists() else 1\n"
            "p.write_text(str(n))\n"
            "time.sleep(0.03)\n"
            'sys.stderr.write("npm error code ERR_SSL_BAD_RECORD_TYPE\\n"\n'
            '                 "npm error request to https://registry.npmjs.org/foo failed\\n")\n'
            "sys.exit(1)\n"
        ),
        encoding="utf-8",
    )
    transient_cmd = f"python3 {transient_script}"

    cfg = load_config(temp_repo).model_copy(
        update={
            "max_concurrent_runs": 2,
            "max_concurrent_verify": 1,
            "max_autofix_rounds": 2,
            "verify_transient_retries": 1,
            "default_verify_cmd": "pytest -q",
        }
    )
    verify_sem = threading.Semaphore(1)
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=cfg.protected_paths,
        prepend_worktree_pythonpath=True,
        verify_semaphore=verify_sem,
        verify_transient_retries=1,
        verify_retry_backoff_sec=0.15,
    )
    runner = TrackingRunner(
        {
            "FIX-001": MockScenario(initial_files={"app/transient_a.py": "A = 1\n"}),
            "FIX-002": MockScenario(initial_files={"app/healthy_b.py": "B = 2\n"}),
        }
    )
    engine, spec_store, _sb, _host = _build_engine(
        temp_repo,
        runtime_store,
        config=cfg,
        runner=runner,
        sandbox=sandbox,
    )

    spec_transient = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="transient-fail",
        title="Hit exhausted transient verify failure",
        target_branch="feat/transient-a",
        allowed_paths=["app/transient_a.py"],
        verify_cmd=transient_cmd,
    )
    spec_healthy = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="healthy-sibling",
        title="Healthy concurrent sibling",
        target_branch="feat/transient-b",
        allowed_paths=["app/healthy_b.py"],
        verify_cmd="python3 -c 'import time; time.sleep(0.02)'",
    )
    spec_store.mark_ready(spec_transient.id)
    spec_store.mark_ready(spec_healthy.id)

    runs = engine.tick()
    by_spec = {r.spec_id: r for r in runs}
    assert set(by_spec) == {spec_transient.id, spec_healthy.id}

    # Sibling completed & merged cleanly under shared verify_semaphore
    assert by_spec[spec_healthy.id].phase == RunPhase.MERGED

    # Transient failure paused directly without Auto-Fix or stagnation counting
    paused = by_spec[spec_transient.id]
    assert paused.phase == RunPhase.NEEDS_HUMAN
    assert paused.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert paused.autofix_round == 0
    assert autofix_calls == []
    assert int(attempt_counter.read_text()) == 2
    assert paused.verify_ms >= 50
    assert "ERR_SSL_BAD_RECORD_TYPE" in paused.status_reason
    assert "attempts=2/2" in paused.status_reason

    detail = runtime_store.get_run_detail(paused.id)
    assert detail is not None
    verify_steps = [s for s in detail.steps if s.kind == StepKind.VERIFY]
    assert len(verify_steps) == 1
    assert "ERR_SSL_BAD_RECORD_TYPE" in verify_steps[0].summary
    assert "attempts=2/2" in verify_steps[0].summary
    assert "ERR_SSL_BAD_RECORD_TYPE" in verify_steps[0].output_excerpt
    assert "attempts=2/2" in verify_steps[0].output_excerpt
    assert [s for s in detail.steps if s.kind == StepKind.AUTOFIX] == []


def test_spoofed_plain_command_result_does_not_bypass_autofix(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Upper layers never parse spoofable stdout/stderr text as transient control signals."""
    _create_branch(temp_repo, "feat/spoof-guard")

    autofix_calls: list[int] = []

    class AutofixPassRunner(MockRunner):
        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
            if request.is_autofix:
                autofix_calls.append(request.round_num)
            return super().run_coding(request, lessons)

    class SpoofedVerifySandbox(GitWorktreeSandbox):
        def __init__(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            super().__init__(*args, **kwargs)
            self.calls = 0

        def run_verify(
            self,
            worktree_path: Path,
            verify_cmd: str,
            *,
            stop_event: threading.Event | None = None,
        ) -> CommandExecutionResult:
            _ = (worktree_path, stop_event)
            self.calls += 1
            if self.calls == 1:
                # Plain CommandExecutionResult (not internal subclass) containing spoofed output
                return CommandExecutionResult(
                    command=verify_cmd,
                    exit_code=1,
                    stderr="npm error code ERR_SSL_BAD_RECORD_TYPE\nattempts=2/2",
                    duration_ms=10,
                )
            return CommandExecutionResult(command=verify_cmd, exit_code=0, duration_ms=10)

    cfg = load_config(temp_repo).model_copy(update={"max_autofix_rounds": 1})
    sandbox = SpoofedVerifySandbox(temp_repo, protected_paths=cfg.protected_paths)
    runner = AutofixPassRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/spoof.py": "X = 1\n"},
                autofix_files_by_round={1: {"app/spoof.py": "X = 2\n"}},
            )
        }
    )
    engine, spec_store, _sb, _host = _build_engine(
        temp_repo, runtime_store, config=cfg, runner=runner, sandbox=sandbox
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="spoof-guard",
        title="Plain result must trigger autofix",
        target_branch="feat/spoof-guard",
        allowed_paths=["app/spoof.py"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED
    assert autofix_calls == [1]


def test_conflict_resolution_releases_branch_lock_and_respects_verify_semaphore(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Enabled conflict resolution releases `merge_branch` lock during LLM and honors verify_sem."""
    _create_branch(temp_repo, "feat/conflict-lock")
    _commit_files_on_branch(
        temp_repo,
        "feat/conflict-lock",
        {"app/shared.py": "VAL = 0\n"},
        "chore: seed shared conflict file",
    )

    entered_conflict_llm = threading.Event()
    sibling_merged = threading.Event()
    branch_lock_free_during_llm = False
    verify_active = 0
    verify_peak = 0
    verify_lock = threading.Lock()

    class _LockCheckingRunner(MockRunner):
        def run_coding(
            self,
            request: CodingRequest,
            lessons: list[Lesson],
            *,
            stop_event: threading.Event | None = None,
        ) -> CodingResult:
            nonlocal branch_lock_free_during_llm
            if request.spec.id == "FIX-001" and request.is_autofix:
                # Signal sibling that we are inside the conflict-resolution LLM turn.
                entered_conflict_llm.set()
                # Sibling targeting the SAME branch must land while we are in the LLM turn!
                assert sibling_merged.wait(timeout=15.0), "Sibling starved on branch lock!"
                branch_lock_free_during_llm = True
                (request.worktree_path / "app" / "shared.py").write_text(
                    "VAL = 3  # merged ours + theirs\n", encoding="utf-8"
                )
                return CodingResult(summary="Resolved conflict cleanly", duration_ms=20)
            return super().run_coding(request, lessons, stop_event=stop_event)

    class _DriftAndSemSandbox(GitWorktreeSandbox):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            self._injected = False

        def resolve_branch_sha(self, branch: str) -> str:
            if branch == "feat/conflict-lock" and not self._injected:
                # Advance target only once after FIX-001's branch exists so FIX-001 hits conflict.
                chk = subprocess.run(
                    ["/usr/bin/git", "rev-parse", "--verify", "refs/heads/fc/FIX-001-conf-one"],
                    cwd=temp_repo,
                    capture_output=True,
                    check=False,
                )
                if chk.returncode == 0:
                    self._injected = True
                    _commit_files_on_branch(
                        temp_repo,
                        "feat/conflict-lock",
                        {"app/shared.py": "VAL = 2  # target advance\n"},
                        "feat: advance target on shared.py",
                    )
            return super().resolve_branch_sha(branch)

        def run_verify(
            self,
            worktree_path: Path,
            verify_cmd: str,
            *,
            stop_event: threading.Event | None = None,
        ) -> CommandExecutionResult:
            nonlocal verify_active, verify_peak
            with verify_lock:
                verify_active += 1
                verify_peak = max(verify_peak, verify_active)
            try:
                return super().run_verify(worktree_path, verify_cmd, stop_event=stop_event)
            finally:
                with verify_lock:
                    verify_active -= 1

    cfg = load_config(temp_repo).model_copy(
        update={
            "max_concurrent_runs": 2,
            "max_concurrent_verify": 1,
            "auto_resolve_conflicts": True,
            "max_conflict_resolve_rounds": 2,
            "path_overlap_policy": PathOverlapPolicy.ALLOW,
            "default_verify_cmd": "python3 -c 'import time; time.sleep(0.02)'",
        }
    )
    runner = _LockCheckingRunner(
        {
            "FIX-001": MockScenario(initial_files={"app/shared.py": "VAL = 1  # spec1\n"}),
            "FIX-002": MockScenario(initial_files={"app/disjoint.py": "OTHER = True\n"}),
        }
    )
    sandbox = _DriftAndSemSandbox(
        temp_repo,
        protected_paths=cfg.protected_paths,
        verify_semaphore=threading.Semaphore(1),
    )

    class _SiblingTrackingHost(LocalGitAdapter):
        def merge_pull_request(self, **kwargs):  # type: ignore[no-untyped-def]
            sha = super().merge_pull_request(**kwargs)
            pr = self.store.get_local_pr(pr_number=kwargs["pr_number"])
            if pr is not None and pr.branch_name.startswith("fc/FIX-002-"):
                sibling_merged.set()
            return sha

    host = _SiblingTrackingHost(temp_repo, runtime_store)
    engine, spec_store, _, _ = _build_engine(
        temp_repo, runtime_store, config=cfg, runner=runner, sandbox=sandbox, host=host
    )
    spec1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="conf-one",
        title="Conflicting spec releasing branch lock",
        target_branch="feat/conflict-lock",
        allowed_paths=["app/shared.py"],
    )
    spec2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="sibling-two",
        title="Same-branch sibling must not starve",
        target_branch="feat/conflict-lock",
        allowed_paths=["app/disjoint.py"],
    )
    spec_store.mark_ready(spec1.id)
    spec_store.mark_ready(spec2.id)

    claimed1 = engine.claim_spec_run(spec1)
    claimed2 = engine.claim_spec_run(spec2)
    assert claimed1 is not None and claimed2 is not None

    results: dict[str, RunRecord] = {}

    def _run1() -> None:
        results[spec1.id] = engine.run_claimed_spec(spec1, claimed1[0], claimed1[1])

    def _run2() -> None:
        assert entered_conflict_llm.wait(timeout=15.0)
        results[spec2.id] = engine.run_claimed_spec(spec2, claimed2[0], claimed2[1])

    t1 = threading.Thread(target=_run1)
    t2 = threading.Thread(target=_run2)
    t1.start()
    t2.start()
    t1.join(timeout=30.0)
    t2.join(timeout=30.0)
    assert not t1.is_alive() and not t2.is_alive()

    assert branch_lock_free_during_llm is True
    assert results[spec2.id].phase == RunPhase.MERGED
    assert results[spec1.id].phase == RunPhase.MERGED
    assert verify_peak >= 1
    assert "VAL = 3" in _git(temp_repo, "show", "feat/conflict-lock:app/shared.py")
    assert "OTHER = True" in _git(temp_repo, "show", "feat/conflict-lock:app/disjoint.py")


def test_conflict_resolution_aborts_cleanly_on_stop_event_and_lease_loss(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """`stop_event` or run lease loss during conflict resolution aborts without commit/push."""
    from datetime import UTC, datetime, timedelta

    from forgecruise.engine._coding import SpecImmutabilityGuard
    from forgecruise.engine._conflict_resolve import resolve_merge_conflict

    _create_branch(temp_repo, "feat/abort-conf")
    _commit_files_on_branch(temp_repo, "feat/abort-conf", {"app/x.py": "X = 0\n"}, "chore: seed x")
    _git(temp_repo, "branch", "fc/FIX-001-abort-test", "feat/abort-conf")
    h_sha = _commit_files_on_branch(
        temp_repo, "fc/FIX-001-abort-test", {"app/x.py": "X = 1\n"}, "feat: ours"
    )
    t_sha = _commit_files_on_branch(
        temp_repo, "feat/abort-conf", {"app/x.py": "X = 2\n"}, "feat: theirs"
    )

    cfg = load_config(temp_repo).model_copy(
        update={"auto_resolve_conflicts": True, "max_conflict_resolve_rounds": 3}
    )
    engine, spec_store, sandbox, _ = _build_engine(temp_repo, runtime_store, config=cfg)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="abort-test",
        title="Abort conflict resolve on stop or lease loss",
        target_branch="feat/abort-conf",
        allowed_paths=["app/x.py"],
    )
    spec_store.mark_ready(spec.id)
    wt, _base = sandbox.checkout_existing_branch(
        spec.id, "fc/FIX-001-abort-test", "feat/abort-conf"
    )
    guard = SpecImmutabilityGuard(spec_store, spec)

    try:
        # 1. stop_event set during LLM turn -> aborts active merge, no commit
        stop_ev = threading.Event()

        class _StopDuringResolveRunner(MockRunner):
            def run_coding(
                self, request: CodingRequest, lessons: list[Lesson], **_kw: object
            ) -> CodingResult:
                (request.worktree_path / "app" / "x.py").write_text("X = 3\n", encoding="utf-8")
                stop_ev.set()
                return CodingResult(summary="resolved then stopped", duration_ms=10)

        run1 = runtime_store.create_run(
            RunRecord(
                id=runtime_store.next_run_id(),
                spec_id=spec.id,
                phase=RunPhase.VERIFYING,
                stage=RunStage.CONVERGE,
                branch_name="fc/FIX-001-abort-test",
                target_branch="feat/abort-conf",
                head_sha=h_sha,
            )
        )
        res1 = resolve_merge_conflict(
            engine.runtime,
            spec=spec,
            eval_spec=spec,
            run=run1,
            worktree_path=wt,
            target_sha=t_sha,
            head_sha=h_sha,
            round_num=0,
            active_lessons=[],
            immutability_guard=guard,
            coding_runner=_StopDuringResolveRunner(),
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
            stop_event=stop_ev,
        )
        assert res1.resolved is False
        assert sandbox.get_head_sha(wt) == h_sha
        assert _git(wt, "status", "--porcelain") == ""

        # 2. Lease expires during LLM turn -> aborts active merge, no commit
        run2 = runtime_store.create_run(
            RunRecord(
                id=runtime_store.next_run_id(),
                spec_id=spec.id,
                phase=RunPhase.VERIFYING,
                stage=RunStage.CONVERGE,
                branch_name="fc/FIX-001-abort-test",
                target_branch="feat/abort-conf",
                head_sha=h_sha,
                lease_expires_at=(datetime.now(UTC) + timedelta(minutes=5)).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
            )
        )

        class _ExpireLeaseRunner(MockRunner):
            def run_coding(
                self, request: CodingRequest, lessons: list[Lesson], **_kw: object
            ) -> CodingResult:
                (request.worktree_path / "app" / "x.py").write_text("X = 4\n", encoding="utf-8")
                expired = (datetime.now(UTC) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
                runtime_store.update_run(
                    run2.model_copy(update={"lease_expires_at": expired}),
                    preserve_newer_lease=False,
                )
                return CodingResult(summary="resolved after lease lost", duration_ms=10)

        # Fresh commit on target so stagnation guard does not short-circuit before lease test
        t_sha2 = _commit_files_on_branch(
            temp_repo, "feat/abort-conf", {"app/x.py": "X = 22\n"}, "feat: theirs 2"
        )
        res2 = resolve_merge_conflict(
            engine.runtime,
            spec=spec,
            eval_spec=spec,
            run=run2,
            worktree_path=wt,
            target_sha=t_sha2,
            head_sha=h_sha,
            round_num=0,
            active_lessons=[],
            immutability_guard=guard,
            coding_runner=_ExpireLeaseRunner(),
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
        )
        assert res2.resolved is False
        assert res2.lease_lost is True
        assert sandbox.get_head_sha(wt) == h_sha
        assert _git(wt, "status", "--porcelain") == ""
    finally:
        sandbox.cleanup_worktree(wt)


def test_optimistic_trial_merge_releases_branch_lock_allowing_concurrent_landing(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Slow trial-merge verify releases `merge_branch` so a sibling targeting B lands."""
    from forgecruise.engine.merge_queue import MergeOutcome

    branch = "feat/opt-trial-lock"
    _create_branch(temp_repo, branch)

    spec_a_in_trial = threading.Event()
    spec_b_merged = threading.Event()
    trial_targets: list[str] = []
    trial_lock = threading.Lock()
    spec_b_merge_sha = ""

    class _CoordinatedSandbox(GitWorktreeSandbox):
        def run_verify(  # type: ignore[override]
            self,
            worktree_path: Path,
            verify_cmd: str,
            *,
            stop_event: threading.Event | None = None,
            verify_context: object = None,
            timeout_sec: int | None = None,
        ) -> CommandExecutionResult:
            stage = getattr(verify_context, "verify_stage", None)
            spec_id = getattr(verify_context, "spec_id", None)
            target_sha = getattr(verify_context, "target_sha", None)
            if stage == "merge_trial" and spec_id == "FIX-001":
                with trial_lock:
                    attempt = len(trial_targets) + 1
                    assert isinstance(target_sha, str)
                    trial_targets.append(target_sha)
                if attempt == 1:
                    # Signal Spec B that Spec A is inside unlocked trial-merge verify.
                    spec_a_in_trial.set()
                    # Deadlocks if Spec A still holds merge_branch(branch)!
                    assert spec_b_merged.wait(timeout=15.0), "Sibling blocked on merge_branch lock!"
                    return CommandExecutionResult(command=verify_cmd, exit_code=0, duration_ms=35)
                return CommandExecutionResult(command=verify_cmd, exit_code=0, duration_ms=45)
            return super().run_verify(
                worktree_path,
                verify_cmd,
                stop_event=stop_event,
                verify_context=verify_context,  # type: ignore[arg-type]
                timeout_sec=timeout_sec,
            )

    class _TrackingHost(LocalGitAdapter):
        def merge_pull_request(self, **kwargs):  # type: ignore[no-untyped-def]
            nonlocal spec_b_merge_sha
            sha = super().merge_pull_request(**kwargs)
            pr = self.store.get_local_pr(pr_number=kwargs["pr_number"])
            if pr is not None and pr.branch_name.startswith("fc/FIX-002-"):
                spec_b_merge_sha = sha
                spec_b_merged.set()
            return sha

    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_branches": [],
            "max_concurrent_runs": 2,
            "max_concurrent_verify": 2,
            "path_overlap_policy": PathOverlapPolicy.ALLOW,
            "merge_freshness_policy": MergeFreshnessPolicy.TRIAL_MERGE_VERIFY,
            "default_verify_cmd": "true",
        }
    )
    runner = MockRunner(
        {
            "FIX-001": MockScenario(initial_files={"app/opt_a.py": "A = 1\n"}),
            "FIX-002": MockScenario(initial_files={"app/opt_b.py": "B = 2\n"}),
        }
    )
    sandbox = _CoordinatedSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = _TrackingHost(temp_repo, runtime_store)
    engine, spec_store, _, _ = _build_engine(
        temp_repo, runtime_store, config=cfg, runner=runner, sandbox=sandbox, host=host
    )

    spec_a = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="opt-a",
        title="Spec A with slow trial-merge verify",
        target_branch=branch,
        allowed_paths=["app/opt_a.py"],
    )
    spec_store.mark_ready(spec_a.id)
    engine.hold_spec(spec_a.id, reason="stage landing")
    run_a = engine.execute_spec(spec_a)
    assert run_a.phase == RunPhase.NEEDS_HUMAN and run_a.pr_number is not None

    # Advance target branch once so Spec A requires trial-merge verify, while Spec B starts fresh.
    t1_sha = _commit_files_on_branch(
        temp_repo, branch, {"app/drift_seed.py": "SEED = 1\n"}, "feat: drift seed"
    )
    spec_b = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="opt-b",
        title="Spec B landing concurrently on same branch",
        target_branch=branch,
        allowed_paths=["app/opt_b.py"],
    )
    spec_store.mark_ready(spec_b.id)
    engine.hold_spec(spec_b.id, reason="stage landing")
    run_b = engine.execute_spec(spec_b)
    assert run_b.phase == RunPhase.NEEDS_HUMAN and run_b.pr_number is not None

    engine.unhold_spec(spec_a.id)
    engine.unhold_spec(spec_b.id)
    pr_a = host.get_pull_request(branch_name=run_a.branch_name, pr_number=run_a.pr_number)
    pr_b = host.get_pull_request(branch_name=run_b.branch_name, pr_number=run_b.pr_number)
    assert pr_a is not None and pr_b is not None

    base_verify_ms_a = run_a.verify_ms
    outcomes: dict[str, MergeOutcome] = {}

    def _land_a() -> None:
        outcomes["A"] = engine.merge_queue.land(spec_a, run_a, pr_a, allow_drift_autofix=False)

    def _land_b() -> None:
        assert spec_a_in_trial.wait(timeout=15.0)
        outcomes["B"] = engine.merge_queue.land(spec_b, run_b, pr_b, allow_drift_autofix=False)

    ta = threading.Thread(target=_land_a)
    tb = threading.Thread(target=_land_b)
    ta.start()
    tb.start()
    ta.join(timeout=30.0)
    tb.join(timeout=30.0)
    assert not ta.is_alive() and not tb.is_alive()

    out_a = outcomes["A"]
    out_b = outcomes["B"]
    assert out_b.merged is True
    assert out_b.run.phase == RunPhase.MERGED
    assert out_a.merged is True
    assert out_a.run.phase == RunPhase.MERGED
    assert spec_b_merge_sha
    assert trial_targets == [t1_sha, spec_b_merge_sha]
    expected_verify_ms = base_verify_ms_a + 35 + 45
    assert out_a.run.verify_ms == expected_verify_ms
    persisted_a = runtime_store.get_run(run_a.id)
    assert persisted_a is not None and persisted_a.verify_ms == expected_verify_ms
    assert "A = 1" in _git(temp_repo, "show", f"{branch}:app/opt_a.py")
    assert "B = 2" in _git(temp_repo, "show", f"{branch}:app/opt_b.py")


def test_optimistic_trial_merge_stale_failure_discarded_on_target_advance_hold_and_external_merge(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Unlocked failure disposition discards stale failures on target move, HOLD, or ext merge."""
    b_adv, b_hold, b_ext = "feat/stale-adv", "feat/stale-hold", "feat/stale-ext"
    b_current, b_ci = "feat/current", "feat/ci"
    for br in (b_adv, b_hold, b_ext, b_current, b_ci):
        _create_branch(temp_repo, br)

    t2_adv_sha = ""
    adv_targets: list[str] = []
    hold_cleanups: list[Path] = []
    hold_spec_id = ""
    ext_pr_number = 0

    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_branches": [],
            "publish_commit_status": True,
            "require_checks_on_unprotected": True,
            "merge_freshness_policy": MergeFreshnessPolicy.TRIAL_MERGE_VERIFY,
            "default_verify_cmd": "true",
        }
    )
    runner = MockRunner(
        {
            "FIX-001": MockScenario(initial_files={"app/adv.py": "ADV = 1\n"}),
            "FIX-002": MockScenario(initial_files={"app/hold.py": "HOLD = 1\n"}),
            "FIX-003": MockScenario(initial_files={"app/ext.py": "EXT = 1\n"}),
            "FIX-004": MockScenario(initial_files={"app/current.py": "CURRENT = 1\n"}),
            "FIX-005": MockScenario(initial_files={"app/ci.py": "CI = 1\n"}),
        }
    )
    host = LocalGitAdapter(temp_repo, runtime_store)

    class _RacingFailureSandbox(GitWorktreeSandbox):
        def run_verify(  # type: ignore[override]
            self,
            worktree_path: Path,
            verify_cmd: str,
            *,
            stop_event: threading.Event | None = None,
            verify_context: object = None,
            timeout_sec: int | None = None,
        ) -> CommandExecutionResult:
            nonlocal t2_adv_sha
            stage = getattr(verify_context, "verify_stage", None)
            spec_id = getattr(verify_context, "spec_id", None)
            target_sha = getattr(verify_context, "target_sha", None)
            if stage == "merge_trial" and spec_id == "FIX-001":
                assert isinstance(target_sha, str)
                adv_targets.append(target_sha)
                if len(adv_targets) == 1:
                    t2_adv_sha = _commit_files_on_branch(
                        temp_repo, b_adv, {"app/adv_fix.py": "FIXED = 1\n"}, "feat: target move"
                    )
                    return CommandExecutionResult(
                        command=verify_cmd,
                        exit_code=1,
                        stderr="STALE_FAILURE_SHOULD_BE_DISCARDED",
                        duration_ms=25,
                    )
                return CommandExecutionResult(command=verify_cmd, exit_code=0, duration_ms=30)
            if stage == "merge_trial" and spec_id == "FIX-002":
                engine.hold_spec(hold_spec_id, reason="freeze during trial fail")
                return CommandExecutionResult(
                    command=verify_cmd, exit_code=1, stderr="HOLD_RACE_FAIL", duration_ms=20
                )
            if stage == "merge_trial" and spec_id == "FIX-003":
                host.merge_pull_request(
                    pr_number=ext_pr_number,
                    target_branch=b_ext,
                    commit_title="external merge during trial fail",
                )
                return CommandExecutionResult(
                    command=verify_cmd, exit_code=1, stderr="EXT_MERGE_RACE_FAIL", duration_ms=15
                )
            if stage == "merge_trial" and spec_id in {"FIX-004", "FIX-005"}:
                if spec_id == "FIX-005":
                    head = getattr(verify_context, "head_sha", None)
                    assert isinstance(head, str)
                    host.set_commit_status(head, "failure", "ci/test")
                return CommandExecutionResult(
                    command=verify_cmd, exit_code=1, stderr="CURRENT_FAILURE", duration_ms=10
                )
            return super().run_verify(
                worktree_path,
                verify_cmd,
                stop_event=stop_event,
                verify_context=verify_context,  # type: ignore[arg-type]
                timeout_sec=timeout_sec,
            )

        def cleanup_worktree(self, worktree_path: Path) -> None:
            if hold_spec_id and worktree_path.name == hold_spec_id:
                hold_cleanups.append(worktree_path)
            super().cleanup_worktree(worktree_path)

    sandbox = _RacingFailureSandbox(temp_repo, protected_paths=cfg.protected_paths)
    engine, spec_store, _, _ = _build_engine(
        temp_repo, runtime_store, config=cfg, runner=runner, sandbox=sandbox, host=host
    )

    from forgecruise.models import PullRequestInfo, SpecContract

    def _stage_drifted_spec(
        slug: str, branch: str, path: str
    ) -> tuple[SpecContract, RunRecord, PullRequestInfo, str]:
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug=slug,
            title=f"Stale failure test {slug}",
            target_branch=branch,
            allowed_paths=[path],
        )
        spec_store.mark_ready(spec.id)
        engine.hold_spec(spec.id, reason="stage")
        paused = engine.execute_spec(spec)
        assert paused.phase == RunPhase.NEEDS_HUMAN and paused.pr_number is not None
        engine.unhold_spec(spec.id)
        t1 = _commit_files_on_branch(
            temp_repo, branch, {f"app/{slug}_drift.py": "D = 1\n"}, f"feat: drift {slug}"
        )
        pr = host.get_pull_request(branch_name=paused.branch_name, pr_number=paused.pr_number)
        assert pr is not None
        return spec, paused, pr, t1

    # (a) Target advance during failing unlocked trial discards stale log & retries cleanly.
    spec1, run1, pr1, t1_adv = _stage_drifted_spec("stale-adv", b_adv, "app/adv.py")
    base_ms_1 = run1.verify_ms
    out1 = engine.merge_queue.land(spec1, run1, pr1, allow_drift_autofix=True)
    assert out1.merged is True
    assert out1.drift_verify_failure is None
    assert out1.run.phase == RunPhase.MERGED
    assert adv_targets == [t1_adv, t2_adv_sha]
    assert out1.run.verify_ms == base_ms_1 + 25 + 30

    # (b) HOLD arriving during failing unlocked trial pauses spec_held without Auto-Fix or cleanup.
    spec2, run2, pr2, _t1_hold = _stage_drifted_spec("stale-hold", b_hold, "app/hold.py")
    hold_spec_id = spec2.id
    base_ms_2 = run2.verify_ms
    out2 = engine.merge_queue.land(spec2, run2, pr2, allow_drift_autofix=True)
    assert out2.merged is False
    assert out2.drift_verify_failure is None
    assert out2.run.phase == RunPhase.NEEDS_HUMAN
    assert out2.run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert "spec_held" in out2.run.status_reason
    assert hold_cleanups == []
    assert run2.worktree_path is not None and Path(run2.worktree_path).is_dir()
    assert out2.run.verify_ms == base_ms_2 + 20

    # (c) External merge arriving during failing unlocked trial records MERGED cleanly.
    spec3, run3, pr3, _t1_ext = _stage_drifted_spec("stale-ext", b_ext, "app/ext.py")
    ext_pr_number = pr3.number
    base_ms_3 = run3.verify_ms
    out3 = engine.merge_queue.land(spec3, run3, pr3, allow_drift_autofix=True)
    assert out3.merged is True
    assert out3.drift_verify_failure is None
    assert out3.run.phase == RunPhase.MERGED
    assert out3.run.verify_ms == base_ms_3 + 15

    # A current failure reaches Auto-Fix and still publishes the failed trial.
    spec4, run4, pr4, target4 = _stage_drifted_spec("current", b_current, "app/current.py")
    out4 = engine.merge_queue.land(spec4, run4, pr4, allow_drift_autofix=True)
    assert not out4.merged and "CURRENT_FAILURE" in (out4.drift_verify_failure or "")
    assert run4.head_sha
    statuses = host.pr_store.list_local_commit_statuses(sha=run4.head_sha)
    assert len(statuses) == 1 and statuses[0]["state"] == "failure"
    assert target4[:8] in statuses[0]["description"]

    # Independent CI failure during verification must still block Auto-Fix.
    spec5, run5, pr5, _ = _stage_drifted_spec("ci", b_ci, "app/ci.py")
    out5 = engine.merge_queue.land(spec5, run5, pr5, allow_drift_autofix=True)
    assert not out5.merged and out5.drift_verify_failure is None
    assert "no longer ready" in out5.run.status_reason
