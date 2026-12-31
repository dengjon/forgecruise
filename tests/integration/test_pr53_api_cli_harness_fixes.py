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
    monkeypatch.setattr(sys.modules["forgecruise.cli.run"], "build_engine", lambda *a, **kw: engine)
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


def test_harness_api_multi_project_lesson_health_owner_filter_db_degradation_and_zero_subprocesses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FEAT-070: Colliding LES-001/run-001, unmatched owner, missing/corrupt DB, zero subprocess."""
    import subprocess

    from forgecruise.harness.lessons import FilesystemLessonStore
    from forgecruise.models import Lesson, LessonStatus, StepKind, StepStatus, TimelineStep

    save_workspace_config(tmp_path, WorkspaceConfig(runner=RunnerKind.MOCK, host=HostKind.LOCAL))

    for pid, policy_cfg in (
        ("alpha", {"graduation_min_injections": 1, "ineffective_min_injections": 3}),
        ("beta", {"graduation_min_injections": 6, "ineffective_min_injections": 1}),
    ):
        repo = tmp_path / pid
        repo.mkdir()
        pdir = tmp_path / "projects" / pid
        pdir.mkdir(parents=True)
        (pdir / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "project_name": pid,
                    "repo_path": str(repo),
                    "lesson_policy": policy_cfg,
                }
            ),
            encoding="utf-8",
        )
        pctx = load_workspace_project_context(tmp_path, pid)
        spec_store = FilesystemSpecStore(pctx.specs_root, repo_root=pctx.control_root)
        spec_store.ensure_dirs()
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug=f"{pid}-work",
            owner="alice",
            allowed_paths=["app/"],
        )
        lesson_store = FilesystemLessonStore(pctx.lessons_dir)
        lesson_store.save_lesson(
            Lesson(
                id="LES-001",
                title=f"{pid} colliding lesson",
                status=LessonStatus.ACTIVE,
                applies_to_kinds=[SpecKind.FIX],
                path_globs=["app/**"],
                cue=f"SENTINEL_CUE_{pid}",
                guidance=f"SENTINEL_GUIDANCE_{pid}",
                counterexample=f"SENTINEL_COUNTER_{pid}",
                target_categories=["security"],
                created_at="2026-12-01T00:00:00Z",
            )
        )
        if pid == "alpha":
            # Deprecated lesson must NEVER be counted in OverviewResponse.active_lessons_count
            lesson_store.save_lesson(
                Lesson(
                    id="LES-002",
                    title="Alpha deprecated lesson",
                    status=LessonStatus.DEPRECATED,
                    applies_to_kinds=[SpecKind.FIX],
                    path_globs=["app/**"],
                    cue="Cue",
                    guidance="Guidance",
                    deprecated_at="2026-12-10T00:00:00Z",
                )
            )
        with RuntimeStore(pctx.runtime_db) as store:
            store.create_run(
                RunRecord(
                    id="run-001",
                    spec_id=spec.id,
                    phase=RunPhase.MERGED,
                    branch_name=f"fc/{spec.id}",
                    target_branch="main",
                    changed_files=["app/core.py"],
                    lessons_used=["LES-001"],
                    started_at="2026-12-15T00:00:00Z",
                )
            )
            store.add_step(
                TimelineStep(
                    id="st-1",
                    run_id="run-001",
                    seq=1,
                    round_num=0,
                    kind=StepKind.CODING,
                    status=StepStatus.PASSED,
                    summary="coding",
                    lessons_injected=["LES-001"],
                    started_at="2026-12-15T00:01:00Z",
                )
            )
            store.add_step(
                TimelineStep(
                    id="st-2",
                    run_id="run-001",
                    seq=2,
                    round_num=0,
                    kind=StepKind.REVIEW,
                    status=StepStatus.PASSED,
                    summary="review",
                    started_at="2026-12-15T00:02:00Z",
                )
            )
            if pid == "beta":
                store.add_findings(
                    [
                        ReviewFinding(
                            id="f-beta-sec",
                            run_id="run-001",
                            round_num=0,
                            severity=FindingSeverity.BLOCKER,
                            category="security",
                            file_path="app/core.py",
                            title="Beta security recurrence",
                        )
                    ]
                )

    def _forbid_subprocess(*_a: object, **_kw: object) -> None:
        raise AssertionError("GET /api/harness must never spawn subprocesses")

    with TestClient(create_workspace_app(tmp_path)) as client:
        # Overview counts strictly LessonStatus.ACTIVE (alpha has 1 active + 1 deprecated; beta 1)
        overview = client.get("/api/overview").json()
        assert overview["active_lessons_count"] == 2
        alpha_overview = client.get("/api/overview?project=alpha").json()
        assert alpha_overview["active_lessons_count"] == 1

        # Prove zero subprocesses across both multi-project and single-project GET /api/harness
        with monkeypatch.context() as mp:
            mp.setattr(subprocess, "run", _forbid_subprocess)
            mp.setattr(subprocess, "Popen", _forbid_subprocess)
            merged_resp = client.get("/api/harness")
            alpha_resp = client.get("/api/harness?project=alpha")
            unmatched_owner_resp = client.get("/api/harness?owner=nobody")

        assert merged_resp.status_code == 200
        merged = merged_resp.json()
        health_map = {(h["project_id"], h["lesson_id"]): h for h in merged["lesson_health"]}
        assert ("alpha", "LES-001") in health_map
        assert ("beta", "LES-001") in health_map

        alpha_h = health_map[("alpha", "LES-001")]
        beta_h = health_map[("beta", "LES-001")]
        assert alpha_h["inject_runs_count"] == 1
        assert alpha_h["recurrence_runs_count"] == 0
        assert alpha_h["matched_files_count"] is None
        assert alpha_h["churn_commits"] is None
        assert "graduation_ready" in alpha_h["flags"]
        assert "ineffective" not in alpha_h["flags"]

        assert beta_h["inject_runs_count"] == 1
        assert beta_h["recurrence_runs_count"] == 1
        assert "ineffective" in beta_h["flags"]
        assert "graduation_ready" not in beta_h["flags"]

        # Suggestions are template-only (zero cue/guidance/counterexample leakage)
        for sug in merged["suggestions"]:
            blob = f"{sug['title']} {sug['evidence']} {sug['action_hint']} {sug['cli_command']}"
            assert "SENTINEL_CUE_" not in blob
            assert "SENTINEL_GUIDANCE_" not in blob
            assert "SENTINEL_COUNTER_" not in blob
            assert "--to " not in sug["cli_command"]
        assert any(
            "[alpha]" in s["title"] and "graduation-ready" in s["title"]
            for s in merged["suggestions"]
        )
        assert any(
            "[beta]" in s["title"] and "ineffective" in s["title"] for s in merged["suggestions"]
        )

        # Single-project route also works with zero subprocesses
        assert alpha_resp.status_code == 200
        assert alpha_resp.json()["lesson_health"][0]["project_id"] == "alpha"

        # Unmatched owner filter sets evidence_scope="owner_filtered" and suppresses global flags
        assert unmatched_owner_resp.status_code == 200
        owner_data = unmatched_owner_resp.json()
        assert all(h["evidence_scope"] == "owner_filtered" for h in owner_data["lesson_health"])
        assert all("graduation_ready" not in h["flags"] for h in owner_data["lesson_health"])
        assert not any("graduation-ready" in s["title"] for s in owner_data["suggestions"])

    # Separate unknown-path negative check: missing file_path on a beta finding never attributes
    # recurrence or fabricates clean graduation.
    beta_ctx_check = load_workspace_project_context(tmp_path, "beta")
    with sqlite3.connect(beta_ctx_check.runtime_db) as db:
        db.execute("UPDATE review_findings SET file_path = NULL WHERE id = 'f-beta-sec'")
    with TestClient(create_workspace_app(tmp_path)) as client:
        unk_resp = client.get("/api/harness?project=beta")
        assert unk_resp.status_code == 200
        unk_beta = unk_resp.json()["lesson_health"][0]
        assert unk_beta["inject_runs_count"] == 1
        assert unk_beta["reviewed_inject_runs_count"] == 0
        assert unk_beta["recurrence_runs_count"] is None
        assert "ineffective" not in unk_beta["flags"]
        assert "graduation_ready" not in unk_beta["flags"]

    # Corrupt alpha DB and delete beta DB -> graceful evidence_scope="unavailable"
    alpha_ctx = load_workspace_project_context(tmp_path, "alpha")
    beta_ctx = load_workspace_project_context(tmp_path, "beta")
    with sqlite3.connect(alpha_ctx.runtime_db) as db:
        db.execute("UPDATE runs SET changed_files_json = 'broken-json'")
    beta_ctx.runtime_db.unlink()

    with TestClient(create_workspace_app(tmp_path)) as client:
        degraded = client.get("/api/harness")
        assert degraded.status_code == 200
        degraded_data = degraded.json()
        assert len(degraded_data["lesson_health"]) == 3
        assert all(h["evidence_scope"] == "unavailable" for h in degraded_data["lesson_health"])
        assert all(h["matched_files_count"] is None for h in degraded_data["lesson_health"])
        assert all(h["churn_commits"] is None for h in degraded_data["lesson_health"])
        assert not any("graduation-ready" in s["title"] for s in degraded_data["suggestions"])
        assert not any("ineffective" in s["title"] for s in degraded_data["suggestions"])


def test_spec_controls_redaction_v7_ro_fallback_and_control_sse_parity(
    ctx: WorkspaceContext,
) -> None:
    """FEAT-080: SpecView redacts hold metadata, degrades on v7 mode=ro, and streams control SSE."""
    run = seed_run(ctx)
    secret = "ghp_SpecControlSecret987654321"
    with RuntimeStore(ctx.runtime_db) as store:
        store.apply_spec_hold(
            spec_id=run.spec_id,
            held=True,
            reason=f"Hold for audit {secret}",
            actor=f"ops-{secret}",
            run_id=run.id,
        )
        store.apply_spec_verify_profile(
            spec_id=run.spec_id,
            profile_name="strict",
            validator=lambda _cur: (None, -1, 80, True),
            actor="alice",
            run_id=run.id,
        )

    with TestClient(create_app(ctx)) as client:
        resp = client.get(f"/api/specs/{run.spec_id}")
        assert resp.status_code == 200
        assert secret not in resp.text
        data = resp.json()
        assert data["held"] is True
        assert "[REDACTED]" in data["hold_reason"]
        assert "[REDACTED]" in data["held_by"]
        assert data["forced_verify_profile"] == "strict"

        with client.stream("GET", "/api/events", params={"since_id": 0, "max_events": 2}) as stream:
            sse_text = "".join(stream.iter_text())
        assert "event: run.held" in sse_text
        assert "event: run.verify_profile_escalated" in sse_text
        assert secret not in sse_text

    # Downgrade to v7 and verify mode=ro read leaves PRAGMA user_version at 7 with default fields.
    with sqlite3.connect(str(ctx.runtime_db)) as raw:
        raw.execute("DROP TABLE spec_controls")
        raw.execute("DROP INDEX IF EXISTS idx_control_intents_request_id")
        raw.execute("PRAGMA user_version = 7;")
        raw.commit()

    with TestClient(create_app(ctx)) as client:
        v7_spec = client.get(f"/api/specs/{run.spec_id}").json()
        assert v7_spec["held"] is False
        assert v7_spec["hold_reason"] is None
        assert v7_spec["held_by"] is None
        assert v7_spec["forced_verify_profile"] is None

    with sqlite3.connect(str(ctx.runtime_db)) as verify:
        assert int(verify.execute("PRAGMA user_version;").fetchone()[0]) == 7


def test_research_api_ro_authorizer_and_owner_filtered_sse(ctx: WorkspaceContext) -> None:
    """Verify strict mode=ro zero DDL/DML on /api/specs/{id}/research & owner-scoped SSE."""
    import sqlite3

    from fastapi.testclient import TestClient
    from forgecruise.models import SpecContract, SpecKind, SpecStatus, compute_spec_sha
    from forgecruise.research.models import (
        DiscoveryTask,
        ExperimentTrial,
        ResearchBudget,
        ResearchContract,
    )
    from forgecruise.specs import FilesystemSpecStore

    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    spec_store.save_spec(
        SpecContract(
            id="SPIKE-053",
            slug="ro-research-parity",
            title="Read-only research parity check",
            kind=SpecKind.SPIKE,
            status=SpecStatus.READY,
            target_branch="main",
            owner="alice",
            spec_review=True,
            spec_approved=True,
            research=ResearchContract(
                version=1,
                question="Which parser architecture minimizes latency?",
                backend="discovery-local",
                policy_sha="a" * 64,
                budget=ResearchBudget(wall_seconds=90, trials=3),
                task=DiscoveryTask(
                    mode="A",
                    decision_blocked="Choose parser implementation",
                    source_set_sha="b" * 64,
                    rubric_sha="c" * 64,
                ),
            ),
        )
    )

    with RuntimeStore(ctx.runtime_db) as writer:
        writer.sync_specs(spec_store.list_specs(include_archived=True))
        claimed = writer.claim_research_attempt(
            project_id=ctx.config.project_name,
            spec_id="SPIKE-053",
            spec_sha=compute_spec_sha(spec_store.get_spec("SPIKE-053")),
            base_oid="2" * 40,
            policy_sha="a" * 64,
            backend="discovery-local",
            budget=ResearchBudget(wall_seconds=90, trials=3),
            branch_name="fc/research-SPIKE-053",
            target_branch="main",
        )
        assert claimed is not None
        run, att = claimed
        writer.record_research_trial(
            attempt_id=att.attempt_id,
            project_id=ctx.config.project_name,
            spec_id="SPIKE-053",
            run_id=run.id,
            trial=ExperimentTrial(trial_id="disc-1", seq=1, state="completed"),
            seq_hash="3" * 64,
            owner="alice",
        )

    ro_store = RuntimeStore(ctx.runtime_db, read_only=True)
    writes: list[int] = []
    disallowed = {
        sqlite3.SQLITE_INSERT,
        sqlite3.SQLITE_UPDATE,
        sqlite3.SQLITE_DELETE,
        sqlite3.SQLITE_CREATE_TABLE,
        sqlite3.SQLITE_ALTER_TABLE,
        sqlite3.SQLITE_DROP_TABLE,
    }

    def _auth(action: int, *_args: object) -> int:
        if action in disallowed:
            writes.append(action)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    ro_store._conn.set_authorizer(_auth)  # noqa: SLF001
    try:
        with TestClient(create_app(ctx, store=ro_store, poll_interval_sec=60.0)) as client:
            detail_resp = client.get("/api/specs/SPIKE-053/research")
            assert detail_resp.status_code == 200
            detail = detail_resp.json()
            assert detail["attempt_id"] == att.attempt_id
            assert detail["contract_summary"]["mode"] == "A"
            assert detail["contract_summary"]["decision_blocked"] == "Choose parser implementation"
            assert detail["trials_total"] == 1

            # Owner filter on SSE delivers alice's research.trial_recorded event
            chunks: list[str] = []
            with client.stream(
                "GET",
                "/api/events",
                params={"since_id": 0, "owner": "alice", "max_events": 1},
            ) as stream:
                assert stream.status_code == 200
                for text in stream.iter_text():
                    chunks.append(text)
            assert "event: research.trial_recorded" in "".join(chunks)

        assert writes == []
    finally:
        ro_store.close()
