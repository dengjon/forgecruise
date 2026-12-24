"""Regression coverage for PR 53 sandbox, archival, intent and Orca fixes."""

import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from forgecruise.ade.orca import OrcaAgentRunner, OrcaCancellationUnconfirmedError, OrcaCLIError
from forgecruise.handoff import ControlPlaneSyncer
from forgecruise.models import (
    CodingRequest,
    ControlIntent,
    ControlIntentKind,
    ControlIntentStatus,
    NeedsHumanGate,
    RunPhase,
    SpecKind,
    SpecStatus,
    compute_spec_sha,
)
from forgecruise.scheduler import ConcurrentScheduler, ScheduledProject
from forgecruise.specs import FilesystemSpecStore, SpecValidationError
from forgecruise.workspace import GitWorktreeSandbox, run_subprocess_bounded


@pytest.mark.parametrize("name", [b"odd\xff", b"odd\rname"])
def test_raw_symlink_names(temp_repo: Path, name: bytes) -> None:
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=[])
    spec = FilesystemSpecStore(temp_repo / "specs").create_spec(
        kind=SpecKind.FIX, slug="raw", allowed_paths=["app/", "specs/"]
    )
    (temp_repo / "app" / os.fsdecode(name)).symlink_to(temp_repo.parent)
    result = sandbox.check_path_boundaries(temp_repo, "HEAD", spec)
    assert not result.passed
    assert "resolves outside worktree" in result.reason


def test_detached_pipe_timeout() -> None:
    start = time.monotonic()
    result = run_subprocess_bounded(["/bin/sh", "-c", "setsid sleep 4 & wait"], timeout_sec=0.1)
    assert result.timed_out and result.returncode == 124
    assert time.monotonic() - start < 1


def test_full_duplex_pipes() -> None:
    payload = "导航" * 65536
    result = run_subprocess_bounded(
        ["/bin/sh", "-c", "head -c 200000 /dev/zero >&2; cat"],
        stdin_text=payload,
        timeout_sec=3,
    )
    assert result.stdout == payload
    assert result.stderr == "\x00" * 200000


@pytest.mark.parametrize("component", ["nested", "specs", "active", "archive", "spec", "spec.md"])
def test_store_rejects_symlink_components(tmp_path: Path, component: str) -> None:
    store = FilesystemSpecStore(tmp_path / "nested/specs", repo_root=tmp_path)
    spec = store.create_spec(kind=SpecKind.FIX, slug="safe")
    file = store.resolve_spec_path(spec)
    path = {
        "nested": tmp_path / "nested",
        "specs": store.specs_root,
        "active": store.active_dir,
        "archive": store.archive_dir,
        "spec": file.parent,
        "spec.md": file,
    }[component]
    target = path.rename(tmp_path / "redirect")
    path.symlink_to(target)
    with pytest.raises(SpecValidationError, match="Symlink"):
        store.archive_spec(spec.id)
    assert file.is_file()


def test_occupied_archive_preserved(tmp_path: Path) -> None:
    store = FilesystemSpecStore(tmp_path / "specs")
    spec = store.create_spec(kind=SpecKind.FIX, slug="safe")
    dest = store.archive_dir / store.resolve_spec_path(spec).parent.name
    dest.mkdir()
    (dest / "notes").write_text("keep")
    with pytest.raises(SpecValidationError, match="occupied"):
        store.archive_spec(spec.id)
    assert (dest / "notes").read_text() == "keep"


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=/dev/null", *args], cwd=repo, text=True
    )


@pytest.mark.parametrize("redirect", [True, False])
def test_remote_archive(temp_repo: Path, tmp_path: Path, redirect: bool) -> None:
    store = FilesystemSpecStore(temp_repo / "specs")
    spec = store.create_spec(kind=SpecKind.FIX, slug="safe")
    name = f"{spec.id}-导航[1]"
    store.resolve_spec_path(spec).parent.rename(store.active_dir / name)
    sha = compute_spec_sha(store.get_spec(spec.id))
    external = tmp_path / "external"
    sentinel = external / name / "notes"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text("keep")
    if redirect:
        store.archive_dir.rmdir()
        store.archive_dir.symlink_to(external)
    _git(temp_repo, "add", "specs")
    _git(temp_repo, "commit", "-m", "fixture")
    remote = tmp_path / "remote.git"
    _git(temp_repo, "init", "--bare", str(remote))
    _git(temp_repo, "remote", "add", "origin", str(remote))
    _git(temp_repo, "push", "origin", "main")
    if redirect:
        store.archive_dir.unlink()
    syncer = ControlPlaneSyncer(temp_repo)
    if redirect:
        with pytest.raises(SpecValidationError, match="Symlink"):
            syncer.archive_and_push_spec(spec.id, expected_spec_sha=sha)
        assert sentinel.read_text() == "keep"
    else:
        result = syncer.archive_and_push_spec(spec.id, expected_spec_sha=sha)
        assert result.pushed
        files = _git(remote, "ls-tree", "-rz", "--name-only", "main", "--", "specs")
        assert files == f"specs/archive/{name}/spec.md\x00"
        assert f"specs/active/{name}/spec.md" in result.staged_paths


def _project(name: str, kind: ControlIntentKind) -> ScheduledProject:
    engine = Mock()
    engine.store.list_pending_intents.return_value = [
        ControlIntent(id=1, kind=kind, spec_id="FIX-001")
    ]
    engine.spec_store.get_spec.return_value = Mock(
        id="FIX-001", archived=False, target_branch="main", status=SpecStatus.READY
    )
    engine.store.get_latest_run_for_spec.return_value = Mock(
        id="run",
        head_sha="abc",
        branch_name="feature",
        pr_number=2,
        phase=RunPhase.NEEDS_HUMAN,
        needs_human_gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
    )
    engine.runtime.safe_get_pull_request.return_value = Mock(
        target_branch="main", branch_name="feature"
    )
    engine.runtime.resolve_live_pr_head_sha.return_value = "abc"
    return ScheduledProject(project_id=name, engine=engine, max_concurrent_runs=1)


@pytest.mark.parametrize("pending_abort", [True, False])
def test_project_local_intent_ids(pending_abort: bool) -> None:
    a = _project("a", ControlIntentKind.APPROVE_PR)
    b = _project("b", ControlIntentKind.ABORT)
    scheduler = ConcurrentScheduler(projects=[a, b])
    if pending_abort:
        scheduler._pending_aborts[("a", "FIX-001")] = [
            ControlIntent(id=1, kind=ControlIntentKind.ABORT, spec_id="FIX-001")
        ]
    with ThreadPoolExecutor() as executor:
        scheduler._drain_control_intents(executor, lambda _: None)
    b.engine.abort_spec.assert_called_once_with("FIX-001")
    if not pending_abort:
        pins = a.engine.approve_pr.call_args.kwargs
        assert pins["expected_run_id"] == "run" and pins["expected_head_sha"] == "abc"


@pytest.mark.parametrize("fault", ["missing", "head", "branch", "target", "unknown", "unreviewed"])
def test_approve_requires_live_match(fault: str) -> None:
    project = _project("a", ControlIntentKind.APPROVE_PR)
    engine = project.engine
    lookup = engine.runtime.safe_get_pull_request
    if fault == "missing":
        lookup.return_value = None
    elif fault == "branch":
        lookup.return_value.branch_name = "other"
    elif fault == "target":
        lookup.return_value.target_branch = "other"
    elif fault == "unreviewed":
        engine.store.get_latest_run_for_spec.return_value.head_sha = None
    else:
        engine.runtime.resolve_live_pr_head_sha.return_value = None if fault == "unknown" else "new"
    scheduler = ConcurrentScheduler(projects=[project])
    with ThreadPoolExecutor() as executor:
        assert scheduler._drain_control_intents(executor, lambda _: None) == 0
    assert engine.store.complete_intent.call_args.kwargs["status"] == ControlIntentStatus.FAILED
    engine.approve_pr.assert_not_called()


@pytest.mark.parametrize(
    "code", ["invalid_json", "cli_timeout", "broken_pipe", "session_not_found"]
)
def test_orca_send_rejection_vs_ambiguity(tmp_path: Path, code: str) -> None:
    spec = FilesystemSpecStore(tmp_path / "specs").create_spec(kind=SpecKind.FIX, slug="safe")
    request = CodingRequest(
        run_id="run", spec=spec, worktree_path=tmp_path, base_sha="abc", session_ref="old"
    )
    client = Mock()
    client.agent_send.side_effect = OrcaCLIError(code, code=code)
    client.agent_read.return_value = {
        "state": "idle",
        "entries": [{"role": "assistant", "text": "old"}],
    }
    runner = OrcaAgentRunner(client=client)
    with patch.object(runner, "_launch_and_collect", return_value=("new", "done", 1)) as launch:
        if code == "session_not_found":
            assert runner.run_coding(request, []).session_ref == "new"
            launch.assert_called_once()
        else:
            with pytest.raises(OrcaCancellationUnconfirmedError):
                runner.run_coding(request, [])
            launch.assert_not_called()
