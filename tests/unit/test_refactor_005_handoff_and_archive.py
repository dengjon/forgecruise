"""REFACTOR-005 tests: OS-locked fc/state CAS, snapshots, corrupt isolation, and remote archival."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from forgecruise.config import ProjectConfig, WorkerRole, runtime_db_path, save_config
from forgecruise.engine import WorkflowEngine
from forgecruise.handoff import (
    ArchiveVersionMismatchError,
    ClaimConflictError,
    ControlPlaneSyncer,
    GitStateChannel,
    HandoffError,
    _git_subprocess_env,
    handoff_lock_path,
    handoff_worktree_path,
)
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    RunPhase,
    SpecKind,
    compute_spec_sha,
)
from forgecruise.runners.mock import MockRunner, MockScenario
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox

REPO_ROOT = Path(__file__).resolve().parents[2]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_bare_and_clones(
    tmp_path: Path, clone_names: tuple[str, ...] = ("host-a", "host-b")
) -> tuple[Path, dict[str, Path]]:
    bare = tmp_path / "control.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(bare), str(seed)], check=True)
    _git(seed, "config", "user.name", "Test")
    _git(seed, "config", "user.email", "test@example.invalid")
    (seed / "README.md").write_text("# Control Plane\n", encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-m", "chore: seed control plane")
    _git(seed, "push", "-u", "origin", "main")

    clones: dict[str, Path] = {}
    for name in clone_names:
        dest = tmp_path / name
        subprocess.run(["git", "clone", str(bare), str(dest)], check=True)
        _git(dest, "config", "user.name", "Test")
        _git(dest, "config", "user.email", "test@example.invalid")
        clones[name] = dest
    return bare, clones


def _env(
    spec_id: str,
    *,
    project_id: str = "forgecruise",
    executor_host: str = "laptop-a",
    owner: str | None = "alice",
    spec_sha: str = "sha-v1",
    stage: HandoffStage = HandoffStage.DISPATCH,
    state: HandoffState = HandoffState.RUNNING,
    pr_number: int | None = None,
    coding_ms: int = 0,
    updated_at: str | None = None,
) -> HandoffEnvelope:
    ts = updated_at or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return HandoffEnvelope(
        project_id=project_id,
        spec_id=spec_id,
        spec_sha=spec_sha,
        owner=owner,
        executor_host=executor_host,
        stage=stage,
        state=state,
        branch_name=f"fc/{spec_id}-branch",
        pr_number=pr_number,
        coding_ms=coding_ms,
        updated_at=ts,
    )


def _spawn_barrier_workers(
    worker_script: str, worker_args: list[list[str]]
) -> list[tuple[int, str, str]]:
    """Run multiple Python subprocesses synchronized at an OS pipe barrier."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    procs: list[subprocess.Popen[str]] = []
    ready_pipes: list[int] = []
    go_pipes: list[int] = []

    for args in worker_args:
        r_ready, w_ready = os.pipe()
        r_go, w_go = os.pipe()
        proc = subprocess.Popen(
            [sys.executable, "-c", worker_script, str(w_ready), str(r_go), *args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            pass_fds=(w_ready, r_go),
        )
        os.close(w_ready)
        os.close(r_go)
        procs.append(proc)
        ready_pipes.append(r_ready)
        go_pipes.append(w_go)

    try:
        # Wait until EVERY worker process has imported forgecruise and reached the barrier
        for r_fd in ready_pipes:
            os.read(r_fd, 16)
            os.close(r_fd)
        # Release all workers simultaneously
        for w_fd in go_pipes:
            os.write(w_fd, b"G")
            os.close(w_fd)
        results: list[tuple[int, str, str]] = []
        for proc in procs:
            out, err = proc.communicate(timeout=45)
            results.append((proc.returncode, out.strip(), err.strip()))
        return results
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


def test_multiprocess_flock_shared_worktree_and_two_clone_remote_cas(tmp_path: Path) -> None:
    """Popen + pipe-barrier tests for (a) shared handoff-worktree flock and (b) 2-clone CAS."""
    _bare, clones = _init_bare_and_clones(tmp_path, ("shared", "clone-a", "clone-b", "observer"))

    worker_code = """
import json, os, sys
from pathlib import Path
from forgecruise.handoff import ClaimConflictError, GitStateChannel
from forgecruise.models import HandoffEnvelope, HandoffStage, HandoffState

w_ready = int(sys.argv[1])
r_go = int(sys.argv[2])
repo = Path(sys.argv[3])
spec_id = sys.argv[4]
host = sys.argv[5]
exec_id = sys.argv[6]

ch = GitStateChannel(repo, max_retries=4)
os.write(w_ready, b"R")
os.close(w_ready)
os.read(r_go, 1)
os.close(r_go)

env = HandoffEnvelope(
    project_id="forgecruise",
    spec_id=spec_id,
    spec_sha="sha-1",
    owner="alice",
    executor_host=host,
    stage=HandoffStage.DISPATCH,
    state=HandoffState.CLAIMING,
    branch_name=f"fc/{spec_id}-race",
)
try:
    claimed = ch.claim_spec(env, execution_id=exec_id)
    print(json.dumps({"status": "won", "host": claimed.executor_host, "spec": claimed.spec_id}))
except ClaimConflictError as exc:
    print(json.dumps({"status": "conflict", "owner": exc.owner_host, "spec": exc.spec_id}))
"""

    # (a1) Two processes sharing the SAME handoff-worktree claiming DISTINCT specs succeed cleanly
    distinct_res = _spawn_barrier_workers(
        worker_code,
        [
            [str(clones["shared"]), "FEAT-101", "shared-host", "run-101"],
            [str(clones["shared"]), "FEAT-102", "shared-host", "run-102"],
        ],
    )
    assert all(rc == 0 for rc, _, _ in distinct_res), distinct_res
    distinct_payloads = [json.loads(out) for _, out, _ in distinct_res]
    assert all(item["status"] == "won" for item in distinct_payloads)
    assert _git(handoff_worktree_path(clones["shared"]), "status", "--porcelain") == ""

    # (a2) Two processes sharing the SAME handoff-worktree racing on the SAME spec -> 1 winner
    same_wt_res = _spawn_barrier_workers(
        worker_code,
        [
            [str(clones["shared"]), "FEAT-103", "host-1", "run-a"],
            [str(clones["shared"]), "FEAT-103", "host-2", "run-b"],
        ],
    )
    assert all(rc == 0 for rc, _, _ in same_wt_res), same_wt_res
    same_wt_payloads = [json.loads(out) for _, out, _ in same_wt_res]
    assert sorted(p["status"] for p in same_wt_payloads) == ["conflict", "won"]
    assert _git(handoff_worktree_path(clones["shared"]), "status", "--porcelain") == ""

    # (b) Two separate clones racing on remote fc/state CAS for the SAME spec -> exactly 1 winner
    two_clone_res = _spawn_barrier_workers(
        worker_code,
        [
            [str(clones["clone-a"]), "FEAT-104", "laptop-a", "run-ca"],
            [str(clones["clone-b"]), "FEAT-104", "laptop-b", "run-cb"],
        ],
    )
    assert all(rc == 0 for rc, _, _ in two_clone_res), two_clone_res
    two_clone_payloads = [json.loads(out) for _, out, _ in two_clone_res]
    assert sorted(p["status"] for p in two_clone_payloads) == ["conflict", "won"]

    observer = GitStateChannel(clones["observer"])
    assert observer.pull() is True
    envelopes = {e.spec_id: e for e in observer.list_envelopes(project_id="forgecruise")}
    assert {"FEAT-101", "FEAT-102", "FEAT-103", "FEAT-104"} <= set(envelopes)
    assert _git(handoff_worktree_path(clones["clone-a"]), "status", "--porcelain") == ""
    assert _git(handoff_worktree_path(clones["clone-b"]), "status", "--porcelain") == ""


def test_handoff_ownership_cas_corrupt_json_isolation_and_pinned_snapshot(tmp_path: Path) -> None:
    """Verify same-host rejection, cross-project isolation, corrupt JSON, and lock-free snapshot."""
    _bare, clones = _init_bare_and_clones(tmp_path, ("writer", "reader"))
    writer = GitStateChannel(clones["writer"])
    reader = GitStateChannel(clones["reader"])

    # 1. Cross-project same spec_id isolation + path traversal rejection
    env_alpha = _env("FIX-001", project_id="proj-alpha", executor_host="laptop-a")
    env_beta = _env("FIX-001", project_id="proj-beta", executor_host="laptop-b")
    writer.claim_spec(env_alpha, execution_id="run-alpha-1")
    writer.claim_spec(env_beta, execution_id="run-beta-1")
    assert writer.get_envelope("proj-alpha", "FIX-001") is not None
    assert writer.get_envelope("proj-beta", "FIX-001") is not None

    with pytest.raises(HandoffError, match="Invalid project_id"):
        writer.list_envelopes(project_id="../escape")
    with pytest.raises(HandoffError, match="Invalid project_id"):
        writer.read_envelopes_snapshot(project_id="../escape")

    # 2. Same-host stale execution_id / owner overwrite rejection & blob OID CAS
    with pytest.raises(ClaimConflictError):
        writer.publish_envelope(
            env_alpha.model_copy(update={"coding_ms": 999}),
            execution_id="run-alpha-STALE",
        )
    with pytest.raises(ClaimConflictError):
        writer.publish_envelope(
            env_alpha.model_copy(update={"owner": "bob"}),
            execution_id="run-alpha-1",
        )
    # Identical replay is idempotent
    replayed = writer.claim_spec(env_alpha, execution_id="run-alpha-1")
    assert replayed.spec_id == "FIX-001"

    # Never downgrade MERGED
    merged_env = env_alpha.model_copy(
        update={"stage": HandoffStage.DONE, "state": HandoffState.MERGED}
    )
    writer.publish_envelope(merged_env, execution_id="run-alpha-1")
    with pytest.raises(ClaimConflictError):
        writer.publish_envelope(
            env_alpha.model_copy(update={"state": HandoffState.NEEDS_HUMAN}),
            execution_id="run-alpha-1",
        )
    with pytest.raises(ClaimConflictError):
        writer.claim_spec(env_alpha, allow_same_host_reclaim=True, execution_id="run-alpha-2")

    # 3. Corrupt JSON coexistence: skipped during list/snapshot, NEVER silently overwritten
    corrupt_rel = writer.envelope_rel_path("proj-alpha", "BAD-001")
    corrupt_abs = writer.worktree_path / corrupt_rel
    corrupt_abs.parent.mkdir(parents=True, exist_ok=True)
    corrupt_abs.write_text("{corrupt-json", encoding="utf-8")
    _git(writer.worktree_path, "add", "--", corrupt_rel.as_posix())
    _git(
        writer.worktree_path,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "--only",
        "-m",
        "seed corrupt envelope",
        "--",
        corrupt_rel.as_posix(),
    )
    _git(writer.worktree_path, "push", "origin", "HEAD:refs/heads/fc/state")

    listed = writer.list_envelopes(project_id="proj-alpha", pull_first=False)
    assert [e.spec_id for e in listed] == ["FIX-001"]

    # Writes targeting BAD-001 must NEVER treat the corrupt file as absent
    bad_env = _env("BAD-001", project_id="proj-alpha", executor_host="laptop-a")
    with pytest.raises(HandoffError, match="Invalid handoff envelope JSON"):
        writer.claim_spec(bad_env)
    with pytest.raises(HandoffError, match="Invalid handoff envelope JSON"):
        writer.publish_envelope(bad_env)
    with pytest.raises(HandoffError, match="Invalid handoff envelope JSON"):
        writer.clear_envelope("proj-alpha", "BAD-001")

    # 4. Read-only pinned-OID snapshot reader works lock-free without handoff-worktree or fetch
    _git(clones["reader"], "fetch", "origin", "+refs/heads/fc/state:refs/remotes/origin/fc/state")
    assert not handoff_worktree_path(clones["reader"]).exists()
    lock_file = handoff_lock_path(clones["reader"])
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        # Hold exclusive flock in current process AND verify snapshot still succeeds lock-free
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        snap_all = reader.read_envelopes_snapshot()
        snap_alpha = reader.read_envelopes_snapshot(project_id="proj-alpha")
        assert {(e.project_id, e.spec_id) for e in snap_all} == {
            ("proj-alpha", "FIX-001"),
            ("proj-beta", "FIX-001"),
        }
        assert [e.spec_id for e in snap_alpha] == ["FIX-001"]
        assert not handoff_worktree_path(clones["reader"]).exists()
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def test_ephemeral_remote_archival_preserves_dirty_checkout_and_handles_compensation(
    tmp_path: Path,
) -> None:
    """Remote archival runs in detached worktree leaving modified+staged+untracked files intact."""
    _bare, clones = _init_bare_and_clones(tmp_path, ("user-ws", "bot-ws", "peer"))
    user_ws = clones["user-ws"]
    bot_ws = clones["bot-ws"]

    spec_store_user = FilesystemSpecStore(user_ws / "specs", repo_root=user_ws)
    spec_store_user.ensure_dirs()
    spec = spec_store_user.create_spec(
        kind=SpecKind.FIX,
        slug="dirty-archive",
        title="Archive safely without touching live checkout",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store_user.mark_ready(spec.id)
    expected_sha = compute_spec_sha(spec_store_user.get_spec(spec.id))
    _git(user_ws, "add", "specs/")
    _git(user_ws, "commit", "-m", f"feat(specs): add {spec.id}")
    _git(user_ws, "push", "origin", "main")
    _git(bot_ws, "pull", "--ff-only", "origin", "main")

    # Dirty the user checkout with modified tracked, staged, AND untracked files
    (user_ws / "README.md").write_text("# Locally modified uncommitted\n", encoding="utf-8")
    (user_ws / "staged_note.txt").write_text("staged-content\n", encoding="utf-8")
    _git(user_ws, "add", "staged_note.txt")
    (user_ws / "untracked_draft.md").write_text("untracked-draft\n", encoding="utf-8")

    # Also advance origin/main concurrently from peer to verify retry & zero --autostash
    _git(clones["peer"], "pull", "--ff-only", "origin", "main")
    (clones["peer"] / "PEER.md").write_text("peer commit\n", encoding="utf-8")
    _git(clones["peer"], "add", "PEER.md")
    _git(clones["peer"], "commit", "-m", "chore: peer advance main")
    _git(clones["peer"], "push", "origin", "main")

    syncer = ControlPlaneSyncer(user_ws, specs_root=user_ws / "specs")
    res = syncer.archive_and_push_spec(spec.id, expected_spec_sha=expected_sha)
    assert res.committed is True
    assert res.pushed is True

    # Live dirty checkout is 100% untouched (modified, staged, and untracked all preserved!)
    assert (user_ws / "README.md").read_text(encoding="utf-8") == "# Locally modified uncommitted\n"
    assert (user_ws / "staged_note.txt").read_text(encoding="utf-8") == "staged-content\n"
    assert (user_ws / "untracked_draft.md").read_text(encoding="utf-8") == "untracked-draft\n"
    raw_status = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "status", "--porcelain"],
        cwd=user_ws,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "A  staged_note.txt" in raw_status
    assert " M README.md" in raw_status
    assert "?? untracked_draft.md" in raw_status
    # Zero stash entries created (no --autostash!)
    assert _git(user_ws, "stash", "list") == ""

    # Remote main contains the archived Spec AND re-archiving identical version is idempotent
    _git(bot_ws, "pull", "--ff-only", "origin", "main")
    bot_store = FilesystemSpecStore(bot_ws / "specs", repo_root=bot_ws)
    archived = bot_store.get_spec(spec.id)
    assert archived.archived is True
    idem = syncer.archive_and_push_spec(spec.id, expected_spec_sha=expected_sha)
    assert idem.pushed is True
    assert idem.committed is False

    # Version mismatch pauses with ArchiveVersionMismatchError
    with pytest.raises(ArchiveVersionMismatchError):
        syncer.archive_and_push_spec(spec.id, expected_spec_sha="different-sha-0000")

    # Compensation test: on archival version mismatch, EngineRuntime keeps HandoffState.MERGED
    spec2 = bot_store.create_spec(
        kind=SpecKind.FIX,
        slug="mismatch-comp",
        title="Original title",
        target_branch="main",
        allowed_paths=["app/"],
    )
    bot_store.mark_ready(spec2.id)
    orig_spec2 = bot_store.get_spec(spec2.id)
    _git(bot_ws, "add", "specs/")
    _git(bot_ws, "commit", "-m", f"feat(specs): add {spec2.id}")
    _git(bot_ws, "push", "origin", "main")

    # Mutate spec2 on remote via peer so remote spec_sha differs from orig_spec2
    _git(clones["peer"], "pull", "--ff-only", "origin", "main")
    peer_spec_file = next((clones["peer"] / "specs" / "active").glob(f"{spec2.id}-*/spec.md"))
    peer_spec_file.write_text(
        peer_spec_file.read_text(encoding="utf-8").replace("Original title", "Changed title"),
        encoding="utf-8",
    )
    _git(clones["peer"], "add", "specs/")
    _git(clones["peer"], "commit", "-m", f"docs(specs): edit {spec2.id}")
    _git(clones["peer"], "push", "origin", "main")

    save_config(
        bot_ws,
        ProjectConfig(
            project_name="bot-proj",
            default_branch="main",
            handoff_mode="git_state",
            worker_role=WorkerRole.CONVERGE,
            host_id="bot-host",
        ),
    )
    channel = GitStateChannel(bot_ws, single_repo=True)
    bot_syncer = ControlPlaneSyncer(bot_ws, specs_root=bot_ws / "specs")
    cfg = ProjectConfig(
        project_name="bot-proj",
        default_branch="main",
        handoff_mode="git_state",
        worker_role=WorkerRole.CONVERGE,
        host_id="bot-host",
    )
    with RuntimeStore(runtime_db_path(bot_ws)) as rstore:
        engine = WorkflowEngine(
            repo_root=bot_ws,
            config=cfg,
            spec_store=bot_store,
            store=rstore,
            sandbox=GitWorktreeSandbox(bot_ws, protected_paths=cfg.protected_paths),
            runner=MockRunner(),
            host=LocalGitAdapter(bot_ws, rstore),
            handoff_channel=channel,
            control_plane_syncer=bot_syncer,
        )
        run = rstore.claim_and_create_run(
            spec_id=spec2.id,
            phase=RunPhase.MERGED,
            branch_name=f"fc/{spec2.id}-x",
            target_branch="main",
            max_autofix_rounds=1,
            executor_host="bot-host",
        )
        assert run is not None
        engine.runtime.finalize_archived_spec(spec2.id, spec=orig_spec2, run=run)
        # HandoffState.MERGED MUST stay visible (not cleared!) + compensation event logged
        env_after = channel.get_envelope(None, spec2.id, pull_first=True)
        assert env_after is not None
        assert env_after.state == HandoffState.MERGED
        events = rstore.list_events(limit=20)
        assert any(
            ev.event_type == "archive.pending_compensation"
            and ev.payload.get("version_mismatch") is True
            for ev in events
        )
        # Past timestamp helper sanity
        _ = timedelta(seconds=1)


def test_git_subprocess_env_handles_git_config_count_pairs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Valid GIT_CONFIG_COUNT pairs are preserved; incomplete GIT_CONFIG_COUNT is stripped."""
    _bare, clones = _init_bare_and_clones(tmp_path, ("host-a",))
    channel = GitStateChannel(clones["host-a"])

    # Complete GIT_CONFIG_COUNT + KEY/VALUE pairs pass through and Git succeeds
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.name")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "CI Config User")
    env_valid = _git_subprocess_env()
    assert env_valid.get("GIT_CONFIG_COUNT") == "1"
    assert env_valid.get("GIT_CONFIG_KEY_0") == "user.name"
    assert env_valid.get("GIT_CONFIG_VALUE_0") == "CI Config User"
    channel.claim_spec(_env("FIX-201", executor_host="laptop-a"), execution_id="run-201")
    assert channel.get_envelope("forgecruise", "FIX-201") is not None

    # Incomplete GIT_CONFIG_COUNT (missing KEY/VALUE) must NOT be leaked to break Git with exit 128
    monkeypatch.delenv("GIT_CONFIG_KEY_0", raising=False)
    monkeypatch.delenv("GIT_CONFIG_VALUE_0", raising=False)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    env_incomplete = _git_subprocess_env()
    assert "GIT_CONFIG_COUNT" not in env_incomplete
    channel.claim_spec(_env("FIX-202", executor_host="laptop-a"), execution_id="run-202")
    assert channel.get_envelope("forgecruise", "FIX-202") is not None


def test_publish_envelope_cas_when_absent_or_needs_human(tmp_path: Path) -> None:
    """Verify absent-envelope CAS (expected_* & concurrent delete) and NEEDS_HUMAN ownership."""
    _bare, clones = _init_bare_and_clones(tmp_path, ("host-a", "host-b"))
    ch_a = GitStateChannel(clones["host-a"])
    ch_b = GitStateChannel(clones["host-b"])

    # 1. Explicit expected_* predicates fail when envelope is absent
    absent_env = _env("FIX-301", executor_host="laptop-a")
    with pytest.raises(ClaimConflictError):
        ch_a.publish_envelope(absent_env, expected_owner="alice")
    with pytest.raises(ClaimConflictError):
        ch_a.publish_envelope(absent_env, expected_spec_sha=absent_env.spec_sha)
    with pytest.raises(ClaimConflictError):
        ch_a.publish_envelope(absent_env, expected_stage=HandoffStage.DISPATCH)
    with pytest.raises(ClaimConflictError):
        ch_a.publish_envelope(absent_env, expected_state=HandoffState.RUNNING)
    assert ch_a.get_envelope("forgecruise", "FIX-301") is None

    # 2. Concurrent remote deletion during push-conflict retry must NOT resurrect envelope
    seeded = _env("FIX-302", executor_host="laptop-a", state=HandoffState.RUNNING)
    ch_a.claim_spec(seeded, execution_id="run-302")
    assert ch_b.pull() is True

    orig_push = ch_a._push_once
    injected_delete = False

    def _delete_before_first_push() -> subprocess.CompletedProcess[str]:
        nonlocal injected_delete
        if not injected_delete:
            injected_delete = True
            assert ch_b.clear_envelope("forgecruise", "FIX-302") is True
        return orig_push()

    ch_a._push_once = _delete_before_first_push  # type: ignore[method-assign]
    with pytest.raises(ClaimConflictError):
        ch_a.publish_envelope(
            seeded.model_copy(update={"coding_ms": 42}),
            execution_id="run-302",
        )
    ch_a._push_once = orig_push  # type: ignore[method-assign]
    assert ch_b.get_envelope("forgecruise", "FIX-302", pull_first=True) is None

    # 3. NEEDS_HUMAN enforces same-host owner, spec_sha, execution_id, and stage monotonicity
    nh_env = _env(
        "FIX-303",
        executor_host="laptop-a",
        owner="alice",
        spec_sha="sha-v2",
        stage=HandoffStage.CONVERGE,
        state=HandoffState.NEEDS_HUMAN,
    )
    ch_a.publish_envelope(nh_env, execution_id="run-2")

    # Stale execution_id rejected
    with pytest.raises(ClaimConflictError):
        ch_a.publish_envelope(
            nh_env.model_copy(update={"reason": "stale-run"}),
            execution_id="run-1",
        )
    # Stale spec_sha rejected
    with pytest.raises(ClaimConflictError):
        ch_a.publish_envelope(
            nh_env.model_copy(update={"spec_sha": "sha-v1", "reason": "stale-sha"}),
            execution_id="run-2",
        )
    # Different owner rejected
    with pytest.raises(ClaimConflictError):
        ch_a.publish_envelope(
            nh_env.model_copy(update={"owner": "bob", "reason": "other-owner"}),
            execution_id="run-2",
        )
    # Stage regression (DISPATCH < CONVERGE) rejected
    with pytest.raises(ClaimConflictError):
        ch_a.publish_envelope(
            nh_env.model_copy(update={"stage": HandoffStage.DISPATCH, "reason": "regressed"}),
            execution_id="run-2",
        )

    # Legitimate retry via claim_spec over NEEDS_HUMAN still succeeds
    reclaimed = ch_a.claim_spec(
        nh_env.model_copy(update={"state": HandoffState.RUNNING}),
        allow_same_host_reclaim=True,
        execution_id="run-3",
    )
    assert reclaimed.state == HandoffState.RUNNING

    # Legitimate manual `pr handoff` (execution_id=None, HANDOFF >= DISPATCH) over NEEDS_HUMAN
    disp_nh = _env(
        "FIX-304",
        executor_host="laptop-a",
        owner="alice",
        spec_sha="sha-304",
        stage=HandoffStage.DISPATCH,
        state=HandoffState.NEEDS_HUMAN,
    )
    ch_a.publish_envelope(disp_nh, execution_id="run-304")
    manual_handoff = ch_a.publish_envelope(
        disp_nh.model_copy(
            update={
                "stage": HandoffStage.HANDOFF,
                "state": HandoffState.READY_FOR_CONVERGE,
            }
        )
    )
    assert manual_handoff.state == HandoffState.READY_FOR_CONVERGE


def test_run_full_stage_distinct_profiles_publishes_needs_human_under_cas(
    tmp_path: Path,
) -> None:
    """`run_full_stage` with distinct dispatch/converge profiles keeps stage monotonic on pause."""
    _bare, clones = _init_bare_and_clones(tmp_path, ("full-host",))
    repo = clones["full-host"]
    (repo / "app").mkdir(exist_ok=True)
    (repo / "app" / "x.py").write_text("X = 0\n", encoding="utf-8")
    _git(repo, "add", "app/x.py")
    _git(repo, "commit", "-m", "chore: seed app")
    _git(repo, "push", "origin", "main")

    cfg = ProjectConfig(
        project_name="full-proj",
        default_branch="main",
        handoff_mode="git_state",
        worker_role=WorkerRole.ALL,
        host_id="full-host",
        dispatch_verify_cmd="false",
        converge_verify_cmd="true",
        max_dispatch_autofix_rounds=0,
        max_autofix_rounds=0,
    )
    save_config(repo, cfg)
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.ensure_dirs()
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="distinct-profiles-pause",
        target_branch="main",
        allowed_paths=["app/x.py"],
    )
    spec_store.mark_ready(spec.id)

    channel = GitStateChannel(repo, single_repo=True)
    with RuntimeStore(runtime_db_path(repo)) as rstore:
        engine = WorkflowEngine(
            repo_root=repo,
            config=cfg,
            spec_store=spec_store,
            store=rstore,
            sandbox=GitWorktreeSandbox(repo, protected_paths=cfg.protected_paths),
            runner=MockRunner({spec.id: MockScenario(initial_files={"app/x.py": "X = 1\n"})}),
            host=LocalGitAdapter(repo, rstore),
            handoff_channel=channel,
            control_plane_syncer=ControlPlaneSyncer(repo, specs_root=repo / "specs"),
        )
        runs = engine.tick()
        assert len(runs) == 1
        assert runs[0].phase == RunPhase.NEEDS_HUMAN
        env = channel.get_envelope(None, spec.id, pull_first=True)
        assert env is not None
        assert env.state == HandoffState.NEEDS_HUMAN
        assert env.stage == HandoffStage.CONVERGE


def test_v1_envelope_omits_absent_conversion_evidence() -> None:
    from forgecruise.handoff import _render_envelope_json

    env = _env("FIX-123")
    assert "conversion_approval" not in json.loads(_render_envelope_json(env))
    env.conversion_approval = "key"
    assert json.loads(_render_envelope_json(env))["conversion_approval"] == "key"
