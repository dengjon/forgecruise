"""Regression coverage for PR approval, read-only projections and SSE subscription lifetime."""

import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml
from fastapi.testclient import TestClient
from forgecruise.api.app import create_app, create_workspace_app
from forgecruise.cli.main import app
from forgecruise.config import (
    HostKind,
    ProjectConfig,
    RunnerKind,
    WorkspaceConfig,
    WorkspaceContext,
    load_workspace_project_context,
    resolve_workspace,
    save_config,
    save_workspace_config,
)
from forgecruise.models import (
    FindingSeverity,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    NeedsHumanGate,
    ReviewFinding,
    RunPhase,
    RunRecord,
    SpecKind,
)
from forgecruise.projections import HandoffSnapshotResult
from forgecruise.scheduler import ProcessFileLock
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from starlette.requests import ClientDisconnect
from starlette.types import Message
from typer.testing import CliRunner


@pytest.fixture
def ctx(tmp_path: Path) -> WorkspaceContext:
    save_config(
        tmp_path, ProjectConfig(project_name="test", runner=RunnerKind.MOCK, host=HostKind.LOCAL)
    )
    return resolve_workspace(tmp_path, explicit_path=True)


def seed_run(ctx: WorkspaceContext) -> RunRecord:
    specs = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    specs.ensure_dirs()
    spec = specs.create_spec(kind=SpecKind.FIX, slug="test", owner="alice")
    run = RunRecord(
        id="run-001",
        spec_id=spec.id,
        branch_name="fc/test",
        target_branch="main",
        phase=RunPhase.NEEDS_HUMAN,
        needs_human_gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
        pr_number=53,
        head_sha="a" * 40,
    )
    with RuntimeStore(ctx.runtime_db) as store:
        store.create_run(run)
    return run


def test_approval_pins_both_paths(ctx: WorkspaceContext, monkeypatch: pytest.MonkeyPatch) -> None:
    run = seed_run(ctx)
    engine = Mock()
    engine.approve_pr.return_value = run
    monkeypatch.setattr(
        sys.modules["forgecruise.cli.main"], "build_engine", lambda *a, **kw: engine
    )
    args = [
        "pr",
        "approve",
        run.spec_id,
        "--path",
        str(ctx.control_root),
        "--approver",
        "alice",
        "--json",
    ]
    cli = CliRunner()
    result = cli.invoke(app, args)
    assert result.exit_code == 0, result.output
    engine.approve_pr.assert_called_once_with(
        run.spec_id, approver="alice", expected_run_id=run.id, expected_head_sha=run.head_sha
    )
    with ProcessFileLock(ctx.state_dir / "orchestrator.lock", mode="daemon"):
        result = cli.invoke(app, args)
        assert result.exit_code == 0, result.output
        with RuntimeStore(ctx.runtime_db) as store:
            (intent,) = store.list_pending_intents()
            assert intent.payload == {
                "project_id": "test",
                "approver": "alice",
                "expected_run_id": run.id,
                "head_sha": run.head_sha,
            }
            store.create_run(run.model_copy(update={"id": "run-002", "head_sha": None}))
        result = cli.invoke(app, args)
        assert result.exit_code == 1
        assert "head SHA" in json.loads(result.stdout)["error"]
        with RuntimeStore(ctx.runtime_db) as store:
            assert len(store.list_pending_intents()) == 1


def test_lessons_redacted_before_persistence_and_on_read(ctx: WorkspaceContext) -> None:
    run = seed_run(ctx)
    token = "ghp_0123456789secret"
    with RuntimeStore(ctx.runtime_db) as store:
        store.add_findings(
            [
                ReviewFinding(
                    id="f1",
                    run_id=run.id,
                    round_num=1,
                    severity=FindingSeverity.BLOCKER,
                    title=token,
                    detail=token,
                )
            ]
        )
    cli = CliRunner()
    args = ["--path", str(ctx.control_root)]
    result = cli.invoke(app, ["lesson", "distill", "--run", run.id, *args, "--json"])
    assert result.exit_code == 0, result.output
    assert token not in result.stdout
    lesson = ctx.lessons_dir / "LES-001.yaml"
    assert token not in lesson.read_text()
    raw = yaml.safe_load(lesson.read_text())
    for key in ("title", "cue", "guidance", "counterexample"):
        raw[key] = token
    lesson.write_text(yaml.safe_dump(raw))
    for command in (["list"], ["list", "--json"], ["distill", "--run", run.id, "--json"]):
        result = cli.invoke(app, ["lesson", *command, *args])
        assert result.exit_code == 0, result.output
        assert token not in result.output
    with TestClient(create_app(ctx)) as client:
        response = client.get("/api/harness")
        assert response.json()["lessons"][0]["guidance"] == "[REDACTED]"
        assert token not in response.text


def test_header_disconnect_releases_capacity(ctx: WorkspaceContext) -> None:
    api = create_app(ctx, max_clients=1)
    runtime = api.state.runtime

    async def receive() -> Message:
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        assert message["type"] == "http.response.start"
        assert message["status"] == 200
        raise OSError("disconnected")

    async def exercise() -> None:
        for _ in range(2):
            with pytest.raises(ClientDisconnect):
                await api(
                    {
                        "type": "http",
                        "asgi": {"spec_version": "2.4"},
                        "method": "GET",
                        "path": "/api/events",
                        "headers": [],
                        "query_string": b"",
                    },
                    receive,
                    send,
                )
            assert runtime.active_client_count() == 0

    try:
        asyncio.run(exercise())
    finally:
        runtime.close()


def test_handoff_removal_and_reappearance(
    ctx: WorkspaceContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = HandoffEnvelope(
        project_id="test",
        spec_id="FIX-001",
        spec_sha="a" * 64,
        owner="alice",
        executor_host="remote",
        stage=HandoffStage.CONVERGE,
        state=HandoffState.NEEDS_HUMAN,
    )
    present = HandoffSnapshotResult({env.spec_id: env}, env.updated_at, "local_ref")
    snapshots = iter(
        [
            present,
            HandoffSnapshotResult({}, None, "unavailable"),
            HandoffSnapshotResult({}, None, "empty"),
            present,
        ]
    )
    monkeypatch.setattr(
        sys.modules["forgecruise.api.app"],
        "load_handoff_envelopes_readonly",
        lambda *_: next(snapshots),
    )
    runtime = create_app(ctx).state.runtime
    try:
        assert runtime.poll_once() == []
        assert runtime.poll_once() == []
        (cleared,) = runtime.poll_once()
        assert cleared.spec_id == env.spec_id
        assert cleared.payload == {"owner": "alice", "cleared": True}
        (returned,) = runtime.poll_once()
        assert returned.spec_id == env.spec_id
        assert returned.payload["state"] == "needs_human"
    finally:
        runtime.close()


def test_corrupt_run_json_isolated(tmp_path: Path) -> None:
    save_workspace_config(tmp_path, WorkspaceConfig(runner=RunnerKind.MOCK, host=HostKind.LOCAL))
    for pid in ("alpha", "beta"):
        repo = tmp_path / pid
        repo.mkdir()
        directory = tmp_path / "projects" / pid
        directory.mkdir(parents=True)
        (directory / "config.yaml").write_text(
            yaml.safe_dump({"project_name": pid, "repo_path": str(repo)})
        )
        ctx = load_workspace_project_context(tmp_path, pid)
        seed_run(ctx)
        if pid == "alpha":
            with sqlite3.connect(ctx.runtime_db) as db:
                db.execute("UPDATE runs SET changed_files_json = 'broken'")
    with TestClient(create_workspace_app(tmp_path)) as client:
        projects = {p["project_id"]: p for p in client.get("/api/projects").json()}
        assert projects["alpha"]["runtime_status"] == "error"
        assert projects["alpha"]["runtime_error"]
        assert projects["beta"]["runtime_status"] == "ok"
        overview = client.get("/api/overview").json()
        assert overview["runtime_status"] == "degraded"
        assert "alpha" in overview["runtime_warnings"][0]
        assert len(client.get("/api/specs").json()) == 2
        assert [r["project_id"] for r in client.get("/api/runs").json()] == ["beta"]
        assert client.get("/api/harness").json()["telemetry"]["total_runs"] == 1
        assert client.get("/api/harness?project=alpha").status_code == 200


def test_event_seed_and_replacement(ctx):
    with RuntimeStore(ctx.runtime_db) as writer:
        for n in range(520):
            writer.append_event("spec.updated", str(n))
    runtime = create_app(ctx.control_root).state.runtime
    try:
        seq, epoch = runtime.watermark()
        assert seq == 520 and runtime.poll_once() == []
        other = ctx.runtime_db.with_name("new.db")
        with RuntimeStore(other) as writer:
            writer.append_event("spec.updated", "replacement")
        other.replace(ctx.runtime_db)
        assert [ev.message for ev in runtime.poll_once()] == ["replacement"]
        assert runtime.epoch != epoch
    finally:
        runtime.close()


def test_precheck_does_not_create_runtime_or_local_pr_store(ctx):
    result = CliRunner().invoke(app, ["run", "precheck", "--path", str(ctx.control_root), "--json"])
    assert result.exit_code == 1 and json.loads(result.stdout)["pending"] == []
    assert not ctx.runtime_db.exists()
    assert not ctx.runtime_db.with_name("local_host.db").exists()


def test_projection_token_and_prose_redaction(ctx):
    from forgecruise.projections import redact_text

    for text in ("basic validation failed", "Basic validation failed", "ssh://git@example.org/r"):
        assert redact_text(text) == text
    for token in ("AIza" + "x" * 35, "ASIA" + "0" * 16, "https://bot:p@ss@example.org"):
        assert token not in redact_text(token)
    specs = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    secret = "ghp_" + "a" * 16
    specs.create_spec(kind=SpecKind.FIX, slug="secret", verify_cmd="echo " + secret)
    with TestClient(create_app(ctx.control_root)) as client:
        response = client.get("/api/specs")
        assert response.status_code == 200 and secret not in response.text
