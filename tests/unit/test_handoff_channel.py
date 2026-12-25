"""Unit tests for platform-agnostic `fc/state` Git handoff channel and control-plane sync."""

from __future__ import annotations

import stat
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from forgecruise.handoff import (
    ClaimConflictError,
    ControlPlaneSyncer,
    GitStateChannel,
    HandoffError,
    handoff_worktree_path,
)
from forgecruise.models import (
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    NeedsHumanGate,
    RunPhase,
    RunRecord,
    SpecKind,
    SpecStatus,
)
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore


def _recent_utc_iso(offset_seconds: int = 0) -> str:
    """Return a deterministic ISO-8601 UTC timestamp anchored to current wall-clock time."""
    ts = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=offset_seconds)
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=check,
    )


def _init_repo(repo: Path, *, branch: str = "main") -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", branch)
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@forgecruise.local")
    (repo / ".gitignore").write_text(".forgecruise/state/\n", encoding="utf-8")
    (repo / "README.md").write_text("# Control Plane\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "chore: initial control plane")
    return repo


def _init_bare_remote_with_clones(
    tmp_path: Path, *, clone_names: tuple[str, ...] = ("host-a", "host-b")
) -> tuple[Path, dict[str, Path]]:
    bare = tmp_path / "remote.git"
    bare.mkdir(parents=True, exist_ok=True)
    _git(bare, "init", "--bare", "-b", "main")
    remote_url = f"file://{bare}"

    seed = _init_repo(tmp_path / "seed")
    _git(seed, "remote", "add", "origin", remote_url)
    _git(seed, "push", "-u", "origin", "main")

    clones: dict[str, Path] = {}
    for name in clone_names:
        dest = tmp_path / name
        _git(tmp_path, "clone", remote_url, str(dest))
        _git(dest, "config", "user.name", f"User {name}")
        _git(dest, "config", "user.email", f"{name}@forgecruise.local")
        clones[name] = dest
    return bare, clones


def _install_failing_hooks(repo: Path) -> None:
    hooks_dir = repo / ".git" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    for hook_name in ("pre-commit", "post-checkout"):
        hook_file = hooks_dir / hook_name
        hook_file.write_text("#!/bin/sh\necho 'hook should never run' >&2\nexit 1\n", "utf-8")
        hook_file.chmod(hook_file.stat().st_mode | stat.S_IXUSR)


def _sample_envelope(
    spec_id: str,
    *,
    project_id: str = "forgecruise",
    executor_host: str = "laptop-a",
    stage: HandoffStage = HandoffStage.DISPATCH,
    state: HandoffState = HandoffState.CLAIMING,
    gate: NeedsHumanGate | None = None,
    reason: str = "",
    error_excerpt: str = "",
    pr_number: int | None = None,
    pr_url: str | None = None,
    ade_provider: str | None = None,
    ade_workspace_ref: str | None = None,
    ade_session_ref: str | None = None,
    updated_at: str | None = None,
) -> HandoffEnvelope:
    kwargs: dict[str, object] = {
        "project_id": project_id,
        "spec_id": spec_id,
        "spec_sha": "a" * 64,
        "owner": "alice",
        "executor_host": executor_host,
        "stage": stage,
        "state": state,
        "gate": gate,
        "reason": reason,
        "error_excerpt": error_excerpt,
        "pr_number": pr_number,
        "pr_url": pr_url,
        "ade_provider": ade_provider,
        "ade_workspace_ref": ade_workspace_ref,
        "ade_session_ref": ade_session_ref,
    }
    if updated_at is not None:
        kwargs["updated_at"] = updated_at
    return HandoffEnvelope.model_validate(kwargs)


def test_orphan_branch_creation_never_touches_main_and_supports_local_only(
    tmp_path: Path,
) -> None:
    # 1. Remote-backed multi-project repo with failing hooks installed
    _bare, clones = _init_bare_remote_with_clones(tmp_path / "remote-case", clone_names=("host-a",))
    repo = clones["host-a"]
    _install_failing_hooks(repo)

    before_branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    before_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    channel = GitStateChannel(repo)
    env = _sample_envelope("FEAT-001", project_id="forgecruise", executor_host="laptop-a")
    claimed = channel.claim_spec(env)
    assert claimed.spec_id == "FEAT-001"

    # Main branch and working tree remain completely untouched
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == before_branch
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == before_sha
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""

    # Dedicated worktree under .forgecruise/state/handoff-worktree
    wt = handoff_worktree_path(repo)
    assert wt.is_dir()
    assert (wt / "projects" / "forgecruise" / "specs" / "FEAT-001.json").is_file()

    # fc/state is a true orphan branch with no common ancestor with main
    merge_base = _git(repo, "merge-base", "main", "fc/state", check=False)
    assert merge_base.returncode != 0

    # 2. Pure local-only repo (no origin remote) in single-repo layout
    local_repo = _init_repo(tmp_path / "local-only")
    _install_failing_hooks(local_repo)
    local_channel = GitStateChannel(local_repo, single_repo=True)
    assert local_channel.pull() is False

    local_env = _sample_envelope("FIX-002", project_id="demo", executor_host="workstation-1")
    local_channel.claim_spec(local_env)
    assert (handoff_worktree_path(local_repo) / "specs" / "FIX-002.json").is_file()
    loaded = local_channel.get_envelope("demo", "FIX-002")
    assert loaded is not None
    assert loaded.executor_host == "workstation-1"
    assert _git(local_repo, "status", "--porcelain").stdout.strip() == ""


def test_concurrent_non_conflicting_spec_pushes_succeed_via_rebase(tmp_path: Path) -> None:
    _bare, clones = _init_bare_remote_with_clones(
        tmp_path, clone_names=("host-a", "host-b", "observer")
    )
    ch_a = GitStateChannel(clones["host-a"])
    ch_b = GitStateChannel(clones["host-b"])

    # Force a deterministic concurrent push race: host-a pushes FEAT-001 right before host-b's
    # first push attempt for FEAT-002, guaranteeing host-b's push is rejected and must rebase-retry.
    env_a = _sample_envelope("FEAT-001", executor_host="laptop-a", state=HandoffState.RUNNING)
    env_b = _sample_envelope("FEAT-002", executor_host="laptop-b", state=HandoffState.RUNNING)

    orig_push_b = ch_b._push_once
    injected = {"done": False}

    def _racy_push_b() -> subprocess.CompletedProcess[str]:
        if not injected["done"]:
            injected["done"] = True
            ch_a.claim_spec(env_a)
        return orig_push_b()

    ch_b._push_once = _racy_push_b  # type: ignore[method-assign]
    ch_b.claim_spec(env_b)

    observer = GitStateChannel(clones["observer"])
    assert observer.pull() is True
    listed = observer.list_envelopes(project_id="forgecruise")
    assert [item.spec_id for item in listed] == ["FEAT-001", "FEAT-002"]

    # Also exercise real concurrent threads publishing distinct specs via publish_envelope
    ch_b._push_once = orig_push_b  # type: ignore[method-assign]
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(
            ch_a.publish_envelope,
            _sample_envelope("FEAT-003", executor_host="laptop-a", state=HandoffState.RUNNING),
        )
        f2 = pool.submit(
            ch_b.publish_envelope,
            _sample_envelope("FEAT-004", executor_host="laptop-b", state=HandoffState.RUNNING),
        )
        f1.result()
        f2.result()

    observer.pull()
    assert [item.spec_id for item in observer.list_envelopes(project_id="forgecruise")] == [
        "FEAT-001",
        "FEAT-002",
        "FEAT-003",
        "FEAT-004",
    ]


def test_atomic_same_spec_claim_conflict_and_stale_reclaim(tmp_path: Path) -> None:
    _bare, clones = _init_bare_remote_with_clones(tmp_path, clone_names=("host-a", "host-b"))
    ch_a = GitStateChannel(clones["host-a"])
    ch_b = GitStateChannel(clones["host-b"])

    # 1. Sequential conflict: host-a claims FEAT-001; host-b gets deterministic ClaimConflictError
    ch_a.claim_spec(_sample_envelope("FEAT-001", executor_host="laptop-a"))
    with pytest.raises(ClaimConflictError) as exc_info:
        ch_b.claim_spec(_sample_envelope("FEAT-001", executor_host="laptop-b"))
    assert exc_info.value.spec_id == "FEAT-001"
    assert exc_info.value.owner_host == "laptop-a"
    assert exc_info.value.existing_envelope is not None
    assert exc_info.value.existing_envelope.executor_host == "laptop-a"

    # 2. Simultaneous add/add rebase conflict on FEAT-002
    orig_push_b = ch_b._push_once
    raced = {"done": False}

    def _race_same_spec() -> subprocess.CompletedProcess[str]:
        if not raced["done"]:
            raced["done"] = True
            ch_a.claim_spec(_sample_envelope("FEAT-002", executor_host="laptop-a"))
        return orig_push_b()

    ch_b._push_once = _race_same_spec  # type: ignore[method-assign]
    with pytest.raises(ClaimConflictError) as race_exc:
        ch_b.claim_spec(_sample_envelope("FEAT-002", executor_host="laptop-b"))
    assert race_exc.value.spec_id == "FEAT-002"
    assert race_exc.value.owner_host == "laptop-a"

    # Worktree on host-b must be cleanly reset to origin/fc/state after aborted rebase
    ch_b._push_once = orig_push_b  # type: ignore[method-assign]
    assert _git(ch_b.worktree_path, "status", "--porcelain").stdout.strip() == ""
    winner = ch_b.get_envelope("forgecruise", "FEAT-002")
    assert winner is not None and winner.executor_host == "laptop-a"

    # 3. Expired/stale claim can be reclaimed by another host
    stale_env = _sample_envelope(
        "FEAT-003",
        executor_host="dead-laptop",
        state=HandoffState.RUNNING,
        updated_at="2020-01-01T00:00:00Z",
    )
    ch_a.claim_spec(stale_env)
    reclaimed = ch_b.claim_spec(
        _sample_envelope("FEAT-003", executor_host="laptop-b", state=HandoffState.CLAIMING),
        stale_after_sec=60,
    )
    assert reclaimed.executor_host == "laptop-b"


def test_allow_same_host_reclaim_and_ade_metadata_round_trip(tmp_path: Path) -> None:
    _bare, clones = _init_bare_remote_with_clones(tmp_path, clone_names=("host-a", "host-b"))
    ch_a = GitStateChannel(clones["host-a"])
    ch_b = GitStateChannel(clones["host-b"])

    initial = _sample_envelope(
        "FEAT-010",
        executor_host="laptop-a",
        stage=HandoffStage.DISPATCH,
        state=HandoffState.CLAIMING,
        ade_provider="orca",
        ade_workspace_ref="orca-ws-001",
        ade_session_ref="orca-sess-001",
    )
    ch_a.claim_spec(initial)

    # Default allow_same_host_reclaim=False blocks even the same host
    with pytest.raises(ClaimConflictError):
        ch_a.claim_spec(initial, allow_same_host_reclaim=False)

    # allow_same_host_reclaim=True NEVER relaxes cross-host mutual exclusion
    other_host = _sample_envelope(
        "FEAT-010",
        executor_host="laptop-b",
        stage=HandoffStage.DISPATCH,
        state=HandoffState.CLAIMING,
        ade_provider="orca",
        ade_workspace_ref="orca-ws-999",
    )
    with pytest.raises(ClaimConflictError) as cross_exc:
        ch_b.claim_spec(other_host, allow_same_host_reclaim=True)
    assert cross_exc.value.owner_host == "laptop-a"

    # Same host with allow_same_host_reclaim=True atomically refreshes ADE metadata
    refreshed = initial.model_copy(
        update={
            "state": HandoffState.RUNNING,
            "ade_workspace_ref": "orca-ws-002",
            "ade_session_ref": "orca-sess-002",
            "lessons_used": ["LES-001"],
            "coding_ms": 4200,
            "local_review_ms": 1800,
            "review_profile": "codex-strict",
            "verify_profile": "fast-unit",
        }
    )
    ch_a.claim_spec(refreshed, allow_same_host_reclaim=True)

    # Verify full serialization round-trip from another host
    ch_b.pull()
    loaded = ch_b.get_envelope("forgecruise", "FEAT-010")
    assert loaded is not None
    assert loaded.state == HandoffState.RUNNING
    assert loaded.ade_provider == "orca"
    assert loaded.ade_workspace_ref == "orca-ws-002"
    assert loaded.ade_session_ref == "orca-sess-002"
    assert loaded.lessons_used == ["LES-001"]
    assert loaded.coding_ms == 4200
    assert loaded.local_review_ms == 1800
    assert loaded.review_profile == "codex-strict"
    assert loaded.verify_profile == "fast-unit"


def test_remote_dispatch_failure_without_pr_and_clear_on_merge(tmp_path: Path) -> None:
    _bare, clones = _init_bare_remote_with_clones(tmp_path, clone_names=("laptop", "shared"))
    ch_laptop = GitStateChannel(clones["laptop"])
    ch_shared = GitStateChannel(clones["shared"])

    failure_env = _sample_envelope(
        "FIX-007",
        executor_host="macbook-alice",
        stage=HandoffStage.DISPATCH,
        state=HandoffState.NEEDS_HUMAN,
        gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
        reason="Touched protected_paths without authorization: tests/unit/test_core.py",
        error_excerpt="Path boundary violation on tests/unit/test_core.py",
        pr_number=None,
        pr_url=None,
    )
    ch_laptop.publish_envelope(failure_env)

    # Shared host observes the remote failure snapshot even with zero commits/PRs
    assert ch_shared.pull() is True
    observed = ch_shared.get_envelope("forgecruise", "FIX-007")
    assert observed is not None
    assert observed.state == HandoffState.NEEDS_HUMAN
    assert observed.gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert observed.pr_number is None
    assert observed.pr_url is None
    assert "tests/unit/test_core.py" in observed.error_excerpt

    # Clear obsolete envelope after terminal merge/archive
    assert ch_shared.clear_envelope("forgecruise", "FIX-007") is True
    assert ch_shared.clear_envelope("forgecruise", "FIX-007") is False

    ch_laptop.pull()
    assert ch_laptop.get_envelope("forgecruise", "FIX-007") is None
    assert ch_laptop.list_envelopes(project_id="forgecruise") == []


def test_control_plane_syncer_pull_dirty_skip_and_archive_push(tmp_path: Path) -> None:
    _bare, clones = _init_bare_remote_with_clones(tmp_path, clone_names=("host-a", "host-b"))
    repo_a = clones["host-a"]
    repo_b = clones["host-b"]
    _install_failing_hooks(repo_a)
    _install_failing_hooks(repo_b)

    # Seed two specs on host-a and push
    store_a = FilesystemSpecStore(repo_a / "specs", repo_root=repo_a)
    spec1 = store_a.create_spec(kind=SpecKind.FIX, slug="archive-target", allowed_paths=["app/"])
    spec2 = store_a.create_spec(kind=SpecKind.FIX, slug="concurrent-peer", allowed_paths=["app/"])
    _git(repo_a, "add", "specs")
    _git(repo_a, "commit", "-m", "chore(specs): add initial specs")
    _git(repo_a, "push", "origin", "main")

    syncer_b = ControlPlaneSyncer(repo_b, specs_root=repo_b / "specs")

    # Dirty working tree skips fast-forward pull safely without losing edits
    (repo_b / "scratch.txt").write_text("do not lose\n", encoding="utf-8")
    dirty_res = syncer_b.sync_specs_branch()
    assert dirty_res.status == "skipped_dirty"
    assert (repo_b / "scratch.txt").read_text(encoding="utf-8") == "do not lose\n"

    # Clean working tree fast-forwards cleanly
    (repo_b / "scratch.txt").unlink()
    updated_res = syncer_b.sync_specs_branch()
    assert updated_res.status == "updated"
    assert updated_res.before_sha != updated_res.after_sha
    assert syncer_b.sync_specs_branch().status == "up_to_date"

    # Archive spec1 on host-b alongside unrelated modified AND pre-staged files
    store_b = FilesystemSpecStore(repo_b / "specs", repo_root=repo_b)
    store_b.archive_spec(spec1.id)
    (repo_b / "README.md").write_text("# Unrelated local edit\n", encoding="utf-8")
    (repo_b / "unrelated_staged.txt").write_text("staged elsewhere\n", encoding="utf-8")
    _git(repo_b, "add", "unrelated_staged.txt")

    # Simultaneously push an unrelated commit on host-a to force pull --rebase retry on push
    store_a.mark_ready(spec2.id)
    _git(repo_a, "add", "specs")
    _git(repo_a, "commit", "-m", f"chore(specs): ready {spec2.id}")
    _git(repo_a, "push", "origin", "main")

    archive_res = syncer_b.commit_and_push_archive(spec1.id)
    assert archive_res.committed is True
    assert archive_res.pushed is True
    assert archive_res.commit_sha is not None
    assert any(p.startswith(f"specs/active/{spec1.id}") for p in archive_res.staged_paths)
    assert any(p.startswith(f"specs/archive/{spec1.id}") for p in archive_res.staged_paths)
    assert all(
        "README.md" not in p and "unrelated_staged" not in p for p in archive_res.staged_paths
    )

    # Unrelated local changes must remain uncommitted on host-b
    status_b = _git(repo_b, "status", "--porcelain").stdout
    assert "README.md" in status_b
    assert "unrelated_staged.txt" in status_b

    # host-a pulls and observes spec1 archived while spec2 remains ready
    syncer_a = ControlPlaneSyncer(repo_a, specs_root=repo_a / "specs")
    sync_a_res = syncer_a.sync_specs_branch()
    assert sync_a_res.status == "updated"
    assert store_a.get_spec(spec1.id).archived is True
    assert store_a.get_spec(spec2.id).status == SpecStatus.READY

    # Pure local-only repo without origin remote
    local_only = _init_repo(tmp_path / "no-remote")
    local_syncer = ControlPlaneSyncer(local_only)
    assert local_syncer.sync_specs_branch().status == "skipped_no_remote"


def test_build_spec_views_remote_handoff_projection_and_local_precedence(tmp_path: Path) -> None:
    specs_root = tmp_path / "specs"
    spec_store = FilesystemSpecStore(specs_root, repo_root=tmp_path)
    s_running = spec_store.create_spec(
        kind=SpecKind.FIX, slug="remote-running", allowed_paths=["app/"]
    )
    spec_store.mark_ready(s_running.id)

    s_failed = spec_store.create_spec(
        kind=SpecKind.FIX, slug="remote-dispatch-failed", allowed_paths=["app/"]
    )
    spec_store.mark_ready(s_failed.id)
    failed_file = tmp_path / s_failed.file_path
    failed_content_before = failed_file.read_text(encoding="utf-8")

    s_local_newer = spec_store.create_spec(
        kind=SpecKind.FIX, slug="local-newer-wins", allowed_paths=["app/"]
    )
    spec_store.mark_ready(s_local_newer.id)

    s_archived = spec_store.create_spec(
        kind=SpecKind.FIX, slug="already-archived", allowed_paths=["app/"]
    )
    spec_store.archive_spec(s_archived.id)

    with RuntimeStore(tmp_path / "runtime.db") as store:
        # Local run newer than remote envelope for s_local_newer
        store.create_run(
            RunRecord(
                id="run-001",
                spec_id=s_local_newer.id,
                phase=RunPhase.VERIFYING,
                branch_name=f"fc/{s_local_newer.id}",
                target_branch="main",
                updated_at="2026-12-22T12:00:00Z",
            )
        )

        envelopes = {
            s_running.id: _sample_envelope(
                s_running.id,
                executor_host="laptop-bob",
                stage=HandoffStage.HANDOFF,
                state=HandoffState.READY_FOR_CONVERGE,
                pr_number=42,
                pr_url="https://example.invalid/pr/42",
                updated_at="2026-12-22T11:00:00Z",
            ),
            s_failed.id: _sample_envelope(
                s_failed.id,
                executor_host="laptop-alice",
                stage=HandoffStage.DISPATCH,
                state=HandoffState.NEEDS_HUMAN,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason="Local verification failed after 2 autofix rounds",
                error_excerpt="FAILED tests/test_core.py::test_edge",
                pr_number=None,
                pr_url=None,
                updated_at="2026-12-22T11:30:00Z",
            ),
            s_local_newer.id: _sample_envelope(
                s_local_newer.id,
                executor_host="stale-laptop",
                stage=HandoffStage.DISPATCH,
                state=HandoffState.NEEDS_HUMAN,
                gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                reason="Old remote failure",
                error_excerpt="Old remote excerpt",
                updated_at="2026-12-22T10:00:00Z",
            ),
            s_archived.id: _sample_envelope(
                s_archived.id,
                executor_host="laptop-old",
                stage=HandoffStage.DISPATCH,
                state=HandoffState.RUNNING,
                updated_at="2026-12-22T12:30:00Z",
            ),
        }

        from forgecruise.projections import build_spec_views

        specs = spec_store.list_specs(include_archived=True)
        views = {
            v.id: v
            for v in build_spec_views(
                store,
                specs,
                default_branch="main",
                handoff_envelopes=envelopes,
            )
        }

        # Remote READY_FOR_CONVERGE projects ACTIVE + host + stage + PR metadata
        v_run = views[s_running.id]
        assert v_run.status == SpecStatus.ACTIVE
        assert v_run.executor_host == "laptop-bob"
        assert v_run.handoff_stage == HandoffStage.HANDOFF
        assert v_run.handoff_state == HandoffState.READY_FOR_CONVERGE
        assert v_run.pr_number == 42
        assert v_run.handoff is not None

        # Remote NEEDS_HUMAN projects gate, reason, excerpt, host with pr_number=None
        v_fail = views[s_failed.id]
        assert v_fail.status == SpecStatus.NEEDS_HUMAN
        assert v_fail.active_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "Local verification failed" in v_fail.gate_reason
        assert v_fail.dispatch_error_excerpt == "FAILED tests/test_core.py::test_edge"
        assert v_fail.executor_host == "laptop-alice"
        assert v_fail.handoff_stage == HandoffStage.DISPATCH
        assert v_fail.handoff_state == HandoffState.NEEDS_HUMAN
        assert v_fail.pr_number is None
        assert failed_file.read_text(encoding="utf-8") == failed_content_before

        # Newer local run overrides older remote failure envelope
        v_local = views[s_local_newer.id]
        assert v_local.status == SpecStatus.ACTIVE
        assert v_local.active_gate is None
        assert v_local.executor_host is None
        assert v_local.dispatch_error_excerpt is None

        # Archived spec stays MERGED despite stale envelope
        assert views[s_archived.id].status == SpecStatus.MERGED


def test_same_second_claim_race_prevents_silent_claim_theft(tmp_path: Path) -> None:
    """Two hosts racing to claim an existing NEEDS_HUMAN envelope within the same second
    must never trigger a clean 3-way merge that lets host-b steal host-a's active claim."""
    _bare, clones = _init_bare_remote_with_clones(
        tmp_path, clone_names=("host-a", "host-b", "observer")
    )
    ch_a = GitStateChannel(clones["host-a"])
    ch_b = GitStateChannel(clones["host-b"])

    # Seed existing NEEDS_HUMAN envelope owned by laptop-a
    ch_a.publish_envelope(
        _sample_envelope(
            "FEAT-020",
            executor_host="laptop-a",
            stage=HandoffStage.DISPATCH,
            state=HandoffState.NEEDS_HUMAN,
            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
            reason="previous failure",
            updated_at=_recent_utc_iso(-1),
        )
    )
    assert ch_b.pull() is True

    same_ts = _recent_utc_iso(0)
    claim_a = _sample_envelope(
        "FEAT-020",
        executor_host="laptop-a",
        stage=HandoffStage.DISPATCH,
        state=HandoffState.CLAIMING,
        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
        reason="previous failure",
        updated_at=same_ts,
    )
    claim_b = _sample_envelope(
        "FEAT-020",
        executor_host="laptop-b",
        stage=HandoffStage.DISPATCH,
        state=HandoffState.CLAIMING,
        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
        reason="previous failure",
        updated_at=same_ts,
    )

    orig_push_b = ch_b._push_once
    raced = {"done": False}

    def _race_same_second() -> subprocess.CompletedProcess[str]:
        if not raced["done"]:
            raced["done"] = True
            # laptop-a pushes first (modifies only state + updated_at relative to base)
            ch_a.claim_spec(claim_a)
        return orig_push_b()

    ch_b._push_once = _race_same_second  # type: ignore[method-assign]
    with pytest.raises(ClaimConflictError) as exc_info:
        ch_b.claim_spec(claim_b)
    assert exc_info.value.spec_id == "FEAT-020"
    assert exc_info.value.owner_host == "laptop-a"

    # Remote must preserve laptop-a's active claim cleanly
    observer = GitStateChannel(clones["observer"])
    assert observer.pull() is True
    remote_env = observer.get_envelope("forgecruise", "FEAT-020")
    assert remote_env is not None
    assert remote_env.executor_host == "laptop-a"
    assert remote_env.state == HandoffState.CLAIMING


def test_claim_race_re_evaluates_claimable_remote_transition(tmp_path: Path) -> None:
    """When remote concurrently transitions an envelope to a claimable state (e.g.
    READY_FOR_CONVERGE for a CONVERGE claim), claim_spec must re-evaluate `_can_claim_over`
    and commit cleanly instead of misclassifying as ClaimConflictError."""
    _bare, clones = _init_bare_remote_with_clones(
        tmp_path, clone_names=("laptop", "shared", "observer")
    )
    ch_laptop = GitStateChannel(clones["laptop"])
    ch_shared = GitStateChannel(clones["shared"])

    # Seed an expired envelope so shared's initial pre-commit check passes
    ch_laptop.publish_envelope(
        _sample_envelope(
            "FEAT-021",
            executor_host="laptop-a",
            stage=HandoffStage.DISPATCH,
            state=HandoffState.RUNNING,
            updated_at="2020-01-01T00:00:00Z",
        )
    )
    assert ch_shared.pull() is True

    orig_push_shared = ch_shared._push_once
    raced = {"done": False}

    def _laptop_publishes_handoff_first() -> subprocess.CompletedProcess[str]:
        if not raced["done"]:
            raced["done"] = True
            ch_laptop.publish_envelope(
                _sample_envelope(
                    "FEAT-021",
                    executor_host="laptop-a",
                    stage=HandoffStage.HANDOFF,
                    state=HandoffState.READY_FOR_CONVERGE,
                    pr_number=77,
                    updated_at=_recent_utc_iso(-1),
                )
            )
        return orig_push_shared()

    ch_shared._push_once = _laptop_publishes_handoff_first  # type: ignore[method-assign]
    converge_claim = _sample_envelope(
        "FEAT-021",
        executor_host="shared-host",
        stage=HandoffStage.CONVERGE,
        state=HandoffState.CONVERGING,
        pr_number=77,
        updated_at=_recent_utc_iso(0),
    )
    claimed = ch_shared.claim_spec(converge_claim)
    assert claimed.executor_host == "shared-host"
    assert claimed.stage == HandoffStage.CONVERGE

    observer = GitStateChannel(clones["observer"])
    observer.pull()
    remote_env = observer.get_envelope("forgecruise", "FEAT-021")
    assert remote_env == converge_claim


@pytest.mark.parametrize("same_timestamp", [True, False])
def test_identical_boundary_resume_cannot_claim_twice_or_roll_back_winner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, same_timestamp: bool
) -> None:
    _bare, clones = _init_bare_remote_with_clones(tmp_path)
    winner = GitStateChannel(clones["host-a"])
    loser = GitStateChannel(clones["host-b"])
    paused = _sample_envelope(
        "FEAT-026",
        stage=HandoffStage.CONVERGE,
        state=HandoffState.NEEDS_HUMAN,
        gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
    )
    winner.publish_envelope(paused, execution_id="run-106")
    _, paused_oid = loser.get_envelope_with_oid("forgecruise", paused.spec_id, pull_first=True)
    active = paused.model_copy(update={"state": HandoffState.CONVERGING, "gate": None})
    push = loser._push_once

    def win_before_push() -> subprocess.CompletedProcess[str]:
        winner.publish_envelope(
            active, expected_state=HandoffState.NEEDS_HUMAN, execution_id="run-106"
        )
        return push()

    # Even without an explicit predicate, a changed blob on retry defeats identical replay.
    replay = active.model_copy(update={"updated_at": _recent_utc_iso(60)})
    monkeypatch.setattr(loser, "_push_once", win_before_push)
    with pytest.raises(ClaimConflictError):
        loser.publish_envelope(active if same_timestamp else replay, execution_id="run-106")

    # A late claimant must fail before reaching the SQLite claim and its rollback path.
    with pytest.raises(ClaimConflictError) as conflict:
        loser.publish_envelope(
            active, expected_state=HandoffState.NEEDS_HUMAN, execution_id="run-106"
        )
    assert conflict.value.existing_envelope == active
    with pytest.raises(ClaimConflictError):
        loser.publish_envelope(active, expected_blob_oid=paused_oid, execution_id="run-106")
    assert winner.get_envelope("forgecruise", paused.spec_id, pull_first=True) == active
    assert winner.publish_envelope(replay, expected_state=HandoffState.CONVERGING) == active


def test_publish_envelope_prevents_hybrid_json_merges_and_enforces_ownership(
    tmp_path: Path,
) -> None:
    """Non-overlapping JSON field edits in publish_envelope must never 3-way merge into
    a hybrid JSON or bypass host ownership."""
    _bare, clones = _init_bare_remote_with_clones(
        tmp_path, clone_names=("host-a", "host-b", "observer")
    )
    ch_a = GitStateChannel(clones["host-a"])
    ch_b = GitStateChannel(clones["host-b"])
    observer = GitStateChannel(clones["observer"])

    base_ts = _recent_utc_iso(0)
    base_env = _sample_envelope(
        "FEAT-022",
        executor_host="laptop-a",
        stage=HandoffStage.DISPATCH,
        state=HandoffState.RUNNING,
        pr_number=None,
        updated_at=base_ts,
    )
    ch_a.claim_spec(base_env)
    assert ch_b.pull() is True

    # 1. Unauthorized cross-host publish over active RUNNING envelope is rejected immediately
    with pytest.raises(ClaimConflictError) as unauth_exc:
        ch_b.publish_envelope(
            base_env.model_copy(update={"executor_host": "laptop-b", "updated_at": base_ts})
        )
    assert unauth_exc.value.spec_id == "FEAT-022"
    assert unauth_exc.value.owner_host == "laptop-a"

    # 2. Valid READY_FOR_CONVERGE takeover by host-b causes host-a's racing publish to fail
    handoff_env = base_env.model_copy(
        update={
            "stage": HandoffStage.HANDOFF,
            "state": HandoffState.READY_FOR_CONVERGE,
            "pr_number": 7,
        }
    )
    ch_a.publish_envelope(handoff_env)
    assert ch_b.pull() is True

    orig_push_a = ch_a._push_once
    raced_cross = {"done": False}

    def _host_b_takes_over_first() -> subprocess.CompletedProcess[str]:
        if not raced_cross["done"]:
            raced_cross["done"] = True
            ch_b.claim_spec(
                handoff_env.model_copy(
                    update={
                        "executor_host": "laptop-b",
                        "stage": HandoffStage.CONVERGE,
                        "state": HandoffState.CONVERGING,
                    }
                )
            )
        return orig_push_a()

    ch_a._push_once = _host_b_takes_over_first  # type: ignore[method-assign]
    with pytest.raises(ClaimConflictError) as cross_exc:
        ch_a.publish_envelope(handoff_env.model_copy(update={"coding_ms": 5000}))
    assert cross_exc.value.spec_id == "FEAT-022"
    assert cross_exc.value.owner_host == "laptop-b"

    observer.pull()
    after_cross = observer.get_envelope("forgecruise", "FEAT-022")
    assert after_cross is not None
    assert after_cross.executor_host == "laptop-b"
    assert after_cross.coding_ms == 0

    # 3. Same-host concurrent modification is rejected (no blind overwrite or hybrid merge)
    ch_a._push_once = orig_push_a  # type: ignore[method-assign]
    assert ch_a.pull() is True
    assert ch_b.pull() is True

    orig_push_b = ch_b._push_once
    raced_same = {"done": False}

    def _same_host_pr_update_first() -> subprocess.CompletedProcess[str]:
        if not raced_same["done"]:
            raced_same["done"] = True
            ch_a.publish_envelope(
                after_cross.model_copy(
                    update={"pr_number": 42, "pr_url": "https://example.invalid/pr/42"}
                )
            )
        return orig_push_b()

    ch_b._push_once = _same_host_pr_update_first  # type: ignore[method-assign]
    desired = after_cross.model_copy(update={"coding_ms": 9000, "pr_number": None, "pr_url": None})
    with pytest.raises(ClaimConflictError) as same_exc:
        ch_b.publish_envelope(desired)
    assert same_exc.value.spec_id == "FEAT-022"
    assert same_exc.value.owner_host == "laptop-b"

    observer.pull()
    after_same = observer.get_envelope("forgecruise", "FEAT-022")
    assert after_same is not None
    assert after_same.pr_number == 42
    assert after_same.coding_ms == 0


def test_claim_spec_unrelated_rebase_failure_raises_handoff_error(tmp_path: Path) -> None:
    """An unrelated rebase conflict on another file must raise HandoffError rather than
    misclassifying as ClaimConflictError just because the target envelope already exists."""
    _bare, clones = _init_bare_remote_with_clones(tmp_path, clone_names=("host-a", "host-b"))
    ch_a = GitStateChannel(clones["host-a"])
    ch_b = GitStateChannel(clones["host-b"])

    # Seed an existing claimable envelope (NEEDS_HUMAN) for FEAT-023 and a peer envelope OTHER-001
    ch_a.publish_envelope(
        _sample_envelope(
            "FEAT-023",
            executor_host="laptop-a",
            state=HandoffState.NEEDS_HUMAN,
            updated_at=_recent_utc_iso(-180),
        )
    )
    ch_a.publish_envelope(
        _sample_envelope(
            "OTHER-001",
            executor_host="laptop-a",
            state=HandoffState.RUNNING,
            reason="base",
            updated_at=_recent_utc_iso(-180),
        )
    )
    assert ch_b.pull() is True

    # Create a local unpushed commit on host-b touching ONLY OTHER-001
    other_rel = ch_b.envelope_rel_path("forgecruise", "OTHER-001")
    ch_b._write_and_commit_envelope(
        other_rel,
        _sample_envelope(
            "OTHER-001",
            executor_host="laptop-b",
            state=HandoffState.RUNNING,
            reason="local-diverged",
            updated_at=_recent_utc_iso(-120),
        ),
        "local unpushed edit on OTHER-001",
    )

    # During host-b's claim of FEAT-023, host-a pushes a conflicting edit to OTHER-001 ONLY
    orig_push_b = ch_b._push_once
    raced = {"done": False}

    def _conflict_on_other_file() -> subprocess.CompletedProcess[str]:
        if not raced["done"]:
            raced["done"] = True
            ch_a.publish_envelope(
                _sample_envelope(
                    "OTHER-001",
                    executor_host="laptop-a",
                    state=HandoffState.RUNNING,
                    reason="remote-diverged",
                    updated_at=_recent_utc_iso(-60),
                )
            )
        return orig_push_b()

    ch_b._push_once = _conflict_on_other_file  # type: ignore[method-assign]
    # Unpushed diverged local worktree state auto-resets to authoritative remote tip so
    # handoff-worktree never wedges permanently; FEAT-023 claim succeeds cleanly while
    # OTHER-001 preserves remote-diverged state.
    claimed = ch_b.claim_spec(
        _sample_envelope(
            "FEAT-023",
            executor_host="laptop-b",
            state=HandoffState.CLAIMING,
            updated_at=_recent_utc_iso(0),
        )
    )
    assert claimed.executor_host == "laptop-b"
    assert _git(ch_b.worktree_path, "status", "--porcelain").stdout.strip() == ""
    other_after = ch_b.get_envelope("forgecruise", "OTHER-001", pull_first=True)
    assert other_after is not None and other_after.reason == "remote-diverged"


def test_failed_push_rolls_back_worktree_without_stranding_local_commits(tmp_path: Path) -> None:
    """Every push-failure exit path across claim_spec, publish_envelope, and clear_envelope
    must roll back local fc/state HEAD so failed mutations never leak or get silently pushed."""
    _bare, clones = _init_bare_remote_with_clones(
        tmp_path, clone_names=("host-a", "host-b", "observer")
    )
    ch_a = GitStateChannel(clones["host-a"])
    ch_b = GitStateChannel(clones["host-b"], max_retries=0)
    observer = GitStateChannel(clones["observer"])

    def _rejected_push() -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=["git", "push"],
            returncode=1,
            stdout="",
            stderr="remote: permission denied",
        )

    # 1. Initial push rejected before origin/fc/state exists (_fetch_remote_branch returns False)
    orig_push_a = ch_a._push_once
    ch_a._push_once = _rejected_push  # type: ignore[method-assign]
    with pytest.raises(HandoffError, match="Failed to push claim for FEAT-030"):
        ch_a.claim_spec(_sample_envelope("FEAT-030", executor_host="laptop-a"))

    assert ch_a.list_envelopes(pull_first=False) == []
    assert _git(ch_a.worktree_path, "status", "--porcelain").stdout.strip() == ""

    # 2. Retries exhausted (max_retries=0) before refs/remotes/origin/fc/state exists
    ch_b._push_once = _rejected_push  # type: ignore[method-assign]
    with pytest.raises(HandoffError, match="Exhausted 0 retries pushing envelope for FEAT-031"):
        ch_b.publish_envelope(_sample_envelope("FEAT-031", executor_host="laptop-b"))

    assert ch_b.list_envelopes(pull_first=False) == []
    assert _git(ch_b.worktree_path, "status", "--porcelain").stdout.strip() == ""

    # Subsequent healthy claim on host-a must NOT push the previously failed FEAT-030 commit
    ch_a._push_once = orig_push_a  # type: ignore[method-assign]
    ch_a.claim_spec(_sample_envelope("FEAT-032", executor_host="laptop-a"))
    assert observer.pull() is True
    assert [env.spec_id for env in observer.list_envelopes(project_id="forgecruise")] == [
        "FEAT-032"
    ]

    # 3. Transient network/auth failure in _fetch_remote_branch during publish_envelope
    #    after origin/fc/state already exists must roll back to origin/fc/state
    ch_a._push_once = _rejected_push  # type: ignore[method-assign]
    orig_fetch_a = ch_a._fetch_remote_branch

    def _failing_fetch() -> bool:
        raise HandoffError("transient network failure on ls-remote")

    ch_a._fetch_remote_branch = _failing_fetch  # type: ignore[method-assign]
    with pytest.raises(HandoffError, match="transient network failure"):
        ch_a.publish_envelope(
            _sample_envelope(
                "FEAT-032",
                executor_host="laptop-a",
                state=HandoffState.NEEDS_HUMAN,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason="failed push should roll back",
            )
        )

    local_after_publish_fail = ch_a.get_envelope("forgecruise", "FEAT-032", pull_first=False)
    assert local_after_publish_fail is not None
    assert local_after_publish_fail.state == HandoffState.CLAIMING
    assert local_after_publish_fail.gate is None

    # 4. Transient network/auth failure in _fetch_remote_branch during clear_envelope
    #    must roll back the local deletion commit so FEAT-032 remains visible locally
    with pytest.raises(HandoffError, match="transient network failure"):
        ch_a.clear_envelope("forgecruise", "FEAT-032")

    local_after_clear_fail = ch_a.get_envelope("forgecruise", "FEAT-032", pull_first=False)
    assert local_after_clear_fail is not None
    assert local_after_clear_fail.spec_id == "FEAT-032"
    assert _git(ch_a.worktree_path, "status", "--porcelain").stdout.strip() == ""

    # Restore helpers and verify subsequent operation succeeds cleanly
    ch_a._push_once = orig_push_a  # type: ignore[method-assign]
    ch_a._fetch_remote_branch = orig_fetch_a  # type: ignore[method-assign]
    assert ch_a.clear_envelope("forgecruise", "FEAT-032") is True
    assert observer.pull() is True
    assert observer.list_envelopes(project_id="forgecruise") == []


def test_commit_and_push_archive_validates_branch_and_detached_head_before_commit(
    tmp_path: Path,
) -> None:
    """commit_and_push_archive must reject branch mismatch or detached HEAD (when pushing)
    BEFORE staging or committing any archive changes."""
    _bare, clones = _init_bare_remote_with_clones(tmp_path, clone_names=("host-a", "observer"))
    repo = clones["host-a"]
    observer_repo = clones["observer"]

    store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec = store.create_spec(kind=SpecKind.FIX, slug="branch-guard", allowed_paths=["app/"])
    _git(repo, "add", "specs")
    _git(repo, "commit", "-m", "chore(specs): add spec")
    _git(repo, "push", "origin", "main")
    main_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # 1. Checked-out branch differs from configured target branch ("main")
    _git(repo, "checkout", "-b", "feature/wip")
    (repo / "wip.txt").write_text("unrelated feature commit\n", encoding="utf-8")
    _git(repo, "add", "wip.txt")
    _git(repo, "commit", "-m", "wip: unrelated work")
    wip_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    store.archive_spec(spec.id)
    syncer_main = ControlPlaneSyncer(repo, specs_root=repo / "specs", branch="main")
    with pytest.raises(HandoffError, match="differs from target branch 'main'"):
        syncer_main.commit_and_push_archive(spec.id)

    # No commit created on feature/wip, nothing staged, origin/main untouched
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == wip_sha
    assert _git(repo, "diff", "--cached", "--name-only").stdout.strip() == ""
    _git(observer_repo, "fetch", "origin", "main")
    assert _git(observer_repo, "rev-parse", "origin/main").stdout.strip() == main_sha

    # 2. Detached HEAD with self.branch="main" configured
    _git(repo, "checkout", "--detach", wip_sha)
    with pytest.raises(HandoffError, match="detached HEAD state, expected branch 'main'"):
        syncer_main.commit_and_push_archive(spec.id)
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == wip_sha
    assert _git(repo, "diff", "--cached", "--name-only").stdout.strip() == ""

    # 3. Detached HEAD with self.branch=None and remote configured
    syncer_auto = ControlPlaneSyncer(repo, specs_root=repo / "specs", branch=None)
    with pytest.raises(HandoffError, match="detached HEAD and no branch configured"):
        syncer_auto.commit_and_push_archive(spec.id)
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == wip_sha
    assert _git(repo, "diff", "--cached", "--name-only").stdout.strip() == ""
