"""Unit tests for telemetry wire models, hub config, and isolated SQLiteTelemetryHubStore."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from forgecruise.models import (
    FindingDelta,
    FindingDisposition,
    FindingSeverity,
    RunPhase,
    RunStage,
    StepKind,
    StepStatus,
)
from forgecruise.telemetry import (
    DEFAULT_FLUSH_DEADLINE_SEC,
    HEARTBEAT_INTERVAL_SEC,
    LATEST_HUB_SCHEMA_VERSION,
    MAX_DIFF_EXCERPT_BYTES,
    MAX_OUTPUT_EXCERPT_BYTES,
    ExportedFinding,
    ExportedRun,
    ExportedStep,
    SQLiteTelemetryHubStore,
    TelemetryBatchRequest,
    TelemetryEntityKind,
    TelemetryHeartbeatRequest,
    TelemetryHubConfig,
    TelemetryOrphanReferenceError,
    TelemetryRevisionConflictError,
    TelemetrySchemaVersionError,
    open_telemetry_hub_store,
    telemetry_hub_db_path,
)
from pydantic import ValidationError


def _make_run(
    *,
    source_run_id: str = "run-001",
    spec_id: str = "FEAT-048",
    phase: RunPhase = RunPhase.CODING,
    source_rev: int = 1,
    started_at: str = "2026-12-20T10:00:00Z",
    updated_at: str = "2026-12-20T10:01:00Z",
    finished_at: str | None = None,
    status_reason: str = "",
) -> ExportedRun:
    return ExportedRun(
        source_run_id=source_run_id,
        spec_id=spec_id,
        spec_sha="sha256-spec-alpha",
        phase=phase,
        stage=RunStage.FULL,
        branch_name="fc/feat-048",
        target_branch="main",
        base_sha="aaa111",
        head_sha="bbb222",
        status_reason=status_reason,
        executor_host="host-alpha",
        lessons_used=["LES-001"],
        changed_files=["forgecruise/telemetry/hub.py"],
        coding_ms=1200,
        started_at=started_at,
        updated_at=updated_at,
        finished_at=finished_at,
        source_rev=source_rev,
    )


def _make_step(
    *,
    source_run_id: str = "run-001",
    step_id: str = "step-001",
    seq: int = 1,
    source_rev: int = 1,
    detail: str = "Coding pass",
    output_excerpt: str = "ok",
    started_at: str = "2026-12-20T10:00:10Z",
) -> ExportedStep:
    return ExportedStep(
        source_run_id=source_run_id,
        step_id=step_id,
        seq=seq,
        round_num=0,
        kind=StepKind.CODING,
        status=StepStatus.PASSED,
        detail=detail,
        output_excerpt=output_excerpt,
        duration_ms=400,
        started_at=started_at,
        finished_at="2026-12-20T10:00:11Z",
        source_rev=source_rev,
    )


def _make_finding(
    *,
    source_run_id: str = "run-001",
    finding_id: str = "finding-001",
    round_num: int = 0,
    source_rev: int = 1,
    title: str = "Missing check",
    diff_excerpt: str = "+check()",
) -> ExportedFinding:
    return ExportedFinding(
        source_run_id=source_run_id,
        finding_id=finding_id,
        origin_finding_id=None,
        round_num=round_num,
        severity=FindingSeverity.MAJOR,
        category="correctness",
        title=title,
        file_path="forgecruise/telemetry/hub.py",
        line=42,
        detail="Guard against negative index",
        evidence_trace="trace line",
        spec_clause="Scope 2",
        disposition=FindingDisposition.ACTIVE,
        disposition_reason="",
        delta=FindingDelta.NEW,
        diff_excerpt=diff_excerpt,
        source_rev=source_rev,
    )


def _make_batch(
    *,
    workspace_id: str = "ws-primary",
    project_id: str = "proj-alpha",
    source_incarnation: str = "inc-laptop-a",
    source_host: str = "laptop-a",
    source_status_rev: int = 1,
    coverage_gap: bool = False,
    runs: list[ExportedRun] | None = None,
    steps: list[ExportedStep] | None = None,
    findings: list[ExportedFinding] | None = None,
) -> TelemetryBatchRequest:
    return TelemetryBatchRequest(
        workspace_id=workspace_id,
        project_id=project_id,
        source_incarnation=source_incarnation,
        source_host=source_host,
        source_status_rev=source_status_rev,
        coverage_gap=coverage_gap,
        runs=runs or [],
        steps=steps or [],
        findings=findings or [],
    )


def test_telemetry_models_strict_extra_forbid_and_constants(tmp_path: Path) -> None:
    assert TelemetryEntityKind.RUN == "run"
    assert TelemetryEntityKind.STEP == "step"
    assert TelemetryEntityKind.FINDING == "finding"
    assert MAX_OUTPUT_EXCERPT_BYTES == 16384
    assert MAX_DIFF_EXCERPT_BYTES == 16384
    assert HEARTBEAT_INTERVAL_SEC == 30
    assert DEFAULT_FLUSH_DEADLINE_SEC == 2.0
    assert telemetry_hub_db_path(tmp_path) == (
        tmp_path / ".forgecruise" / "state" / "telemetry_hub.db"
    )

    # Untrusted authority fields are strictly rejected on ExportedRun.
    base_run = _make_run().model_dump(mode="json")
    for forbidden_field, value in (
        ("suggested_cli", "forgecruise approve FEAT-048"),
        ("boundary_approval", True),
        ("owner", "alice"),
        ("arbitrary_extra", {"k": "v"}),
    ):
        with pytest.raises(ValidationError):
            ExportedRun.model_validate({**base_run, forbidden_field: value})

    # UTF-8 byte limits enforced on excerpts.
    _make_step(output_excerpt="a" * MAX_OUTPUT_EXCERPT_BYTES)
    with pytest.raises(ValidationError):
        _make_step(output_excerpt="a" * (MAX_OUTPUT_EXCERPT_BYTES + 1))

    _make_finding(diff_excerpt="b" * MAX_DIFF_EXCERPT_BYTES)
    with pytest.raises(ValidationError):
        _make_finding(diff_excerpt="b" * (MAX_DIFF_EXCERPT_BYTES + 1))

    # Hub config validates bounds and forbids speculative database fields.
    cfg = TelemetryHubConfig()
    assert cfg.max_batch_bytes == 1_048_576
    assert cfg.stale_run_timeout_sec == 180
    assert cfg.stale_run_timeout_sec > 3 * HEARTBEAT_INTERVAL_SEC
    assert cfg.retention_days == 90

    with pytest.raises(ValidationError):
        TelemetryHubConfig(stale_run_timeout_sec=90)
    with pytest.raises(ValidationError):
        TelemetryHubConfig(max_batch_bytes=1024)
    with pytest.raises(ValidationError):
        TelemetryHubConfig.model_validate({"postgres_dsn": "postgresql://example"})

    # Heartbeat deduplicates active_run_ids and rejects blank entries.
    hb = TelemetryHeartbeatRequest(
        workspace_id="ws-primary",
        project_id="proj-alpha",
        source_incarnation="inc-laptop-a",
        source_host="laptop-a",
        heartbeat_seq=1,
        active_run_ids=["run-001", "run-002", "run-001"],
    )
    assert hb.active_run_ids == ["run-001", "run-002"]
    with pytest.raises(ValidationError):
        TelemetryHeartbeatRequest(
            workspace_id="ws-primary",
            project_id="proj-alpha",
            source_incarnation="inc-laptop-a",
            source_host="laptop-a",
            heartbeat_seq=1,
            active_run_ids=["  "],
        )


def test_read_only_missing_pre_migration_and_future_version(tmp_path: Path) -> None:
    # 1. Missing DB: zero directory/file creation, graceful empty reads, writes blocked.
    ws_missing = tmp_path / "ws-missing"
    db_missing = telemetry_hub_db_path(ws_missing)
    with open_telemetry_hub_store(ws_missing, read_only=True) as ro_missing:
        assert not db_missing.exists()
        assert not db_missing.parent.exists()
        assert ro_missing.schema_version() == 0
        assert ro_missing.list_runs() == []
        assert (
            ro_missing.get_run(
                workspace_id="ws",
                project_id="proj",
                source_incarnation="inc",
                source_run_id="run-001",
            )
            is None
        )
        assert (
            ro_missing.list_steps(
                workspace_id="ws",
                project_id="proj",
                source_incarnation="inc",
                source_run_id="run-001",
            )
            == []
        )
        assert (
            ro_missing.list_findings(
                workspace_id="ws",
                project_id="proj",
                source_incarnation="inc",
                source_run_id="run-001",
            )
            == []
        )
        assert ro_missing.list_changes_since(0) == []
        assert ro_missing.list_source_statuses() == []
        assert ro_missing.sources_seen_count() == 0
        with pytest.raises(sqlite3.OperationalError):
            ro_missing.ingest_batch(_make_batch())
    assert not db_missing.exists()

    # 2. Pre-migration DB (user_version == 0): opens read-only without DDL or mutations.
    pre_db = tmp_path / "pre_migration.db"
    raw_conn = sqlite3.connect(str(pre_db))
    raw_conn.execute("CREATE TABLE placeholder (id INTEGER PRIMARY KEY)")
    raw_conn.commit()
    raw_conn.close()
    size_before = pre_db.stat().st_size

    with SQLiteTelemetryHubStore(pre_db, read_only=True) as ro_pre:
        assert ro_pre.schema_version() == 0
        assert ro_pre.list_runs() == []
        assert ro_pre.list_changes_since(0) == []
        assert ro_pre.list_source_statuses() == []
        assert ro_pre.sources_seen_count() == 0
        with pytest.raises(sqlite3.OperationalError):
            ro_pre.prune_before("2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z")

    assert pre_db.stat().st_size == size_before
    verify_conn = sqlite3.connect(str(pre_db))
    assert int(verify_conn.execute("PRAGMA user_version;").fetchone()[0]) == 0
    verify_conn.close()

    # 3. Future schema version (> LATEST_HUB_SCHEMA_VERSION): rejected in BOTH ro and rw.
    future_db = tmp_path / "future.db"
    f_conn = sqlite3.connect(str(future_db))
    f_conn.execute(f"PRAGMA user_version = {LATEST_HUB_SCHEMA_VERSION + 5};")
    f_conn.commit()
    f_conn.close()

    with pytest.raises(TelemetrySchemaVersionError, match="Upgrade ForgeCruise"):
        SQLiteTelemetryHubStore(future_db, read_only=True)
    with pytest.raises(TelemetrySchemaVersionError, match="Upgrade ForgeCruise"):
        SQLiteTelemetryHubStore(future_db, read_only=False)

    # 4. Read-write open uses WAL mode and migrates to LATEST_HUB_SCHEMA_VERSION,
    #    and read_only=True reads populated data cleanly while rejecting writes.
    ws_rw = tmp_path / "ws-rw"
    now = datetime(2026, 12, 20, 10, 1, 30, tzinfo=UTC)
    with open_telemetry_hub_store(ws_rw, read_only=False) as rw_store:
        assert rw_store.schema_version() == LATEST_HUB_SCHEMA_VERSION
        assert rw_store.journal_mode() == "wal"
        rw_store.ingest_batch(
            _make_batch(
                runs=[_make_run(source_run_id="run-ro-1", spec_id="FEAT-048", source_rev=1)],
                steps=[_make_step(source_run_id="run-ro-1", step_id="step-ro-1", seq=1)],
                findings=[
                    _make_finding(source_run_id="run-ro-1", finding_id="find-ro-1", round_num=1)
                ],
            ),
            now_utc=now,
        )

    with open_telemetry_hub_store(ws_rw, read_only=True) as ro_populated:
        assert ro_populated.schema_version() == LATEST_HUB_SCHEMA_VERSION
        assert len(ro_populated.list_runs(spec_id="feat-048", phases=[RunPhase.CODING])) == 1
        assert ro_populated.list_runs(phases=[RunPhase.MERGED]) == []
        assert (
            len(
                ro_populated.list_findings(
                    workspace_id="ws-primary",
                    project_id="proj-alpha",
                    source_incarnation="inc-laptop-a",
                    source_run_id="run-ro-1",
                    round_num=1,
                )
            )
            == 1
        )
        assert len(ro_populated.list_changes_since(0, project_id="proj-alpha", limit=2)) == 2
        assert ro_populated.sources_seen_count(workspace_id="ws-primary") == 1
        with pytest.raises(sqlite3.OperationalError):
            ro_populated.ingest_batch(_make_batch())


def test_source_rev_monotonicity_noop_and_divergent_conflict(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 20, 10, 1, 30, tzinfo=UTC)
    t1 = t0 + timedelta(seconds=45)
    t2 = t1 + timedelta(seconds=45)

    with open_telemetry_hub_store(tmp_path) as store:
        run_v2 = _make_run(source_rev=2, updated_at="2026-12-20T10:01:00Z", status_reason="coding")
        step_v2 = _make_step(source_rev=2, detail="initial detail")
        finding_v2 = _make_finding(source_rev=2, title="initial title")

        res_first = store.ingest_batch(
            _make_batch(runs=[run_v2], steps=[step_v2], findings=[finding_v2]),
            now_utc=t0,
        )
        assert res_first.accepted_runs == 1
        assert res_first.accepted_steps == 1
        assert res_first.accepted_findings == 1
        assert res_first.changes_recorded == 3

        stored_run = store.get_run(
            workspace_id="ws-primary",
            project_id="proj-alpha",
            source_incarnation="inc-laptop-a",
            source_run_id="run-001",
        )
        assert stored_run is not None
        assert stored_run.last_heartbeat_at == "2026-12-20T10:01:30Z"
        changes_after_first = store.list_changes_since(0)
        assert len(changes_after_first) == 3

        # Exact same source_rev + canonical payload -> strict NO-OP (zero hub_changes, no renewal).
        res_noop = store.ingest_batch(
            _make_batch(runs=[run_v2], steps=[step_v2], findings=[finding_v2]),
            now_utc=t1,
        )
        assert res_noop.noop_runs == 1
        assert res_noop.noop_steps == 1
        assert res_noop.noop_findings == 1
        assert res_noop.changes_recorded == 0
        assert len(store.list_changes_since(0)) == 3
        after_noop = store.get_run(
            workspace_id="ws-primary",
            project_id="proj-alpha",
            source_incarnation="inc-laptop-a",
            source_run_id="run-001",
        )
        assert after_noop is not None
        assert after_noop.last_heartbeat_at == "2026-12-20T10:01:30Z"

        # Older source_rev -> ignored cleanly with zero changes.
        res_old = store.ingest_batch(
            _make_batch(
                runs=[_make_run(source_rev=1, status_reason="stale")],
                steps=[_make_step(source_rev=1, detail="stale")],
                findings=[_make_finding(source_rev=1, title="stale")],
            ),
            now_utc=t1,
        )
        assert res_old.ignored_runs == 1
        assert res_old.ignored_steps == 1
        assert res_old.ignored_findings == 1
        assert res_old.changes_recorded == 0
        assert len(store.list_changes_since(0)) == 3

        # Same source_rev with divergent payload -> TelemetryRevisionConflictError + full rollback.
        with pytest.raises(TelemetryRevisionConflictError):
            store.ingest_batch(
                _make_batch(
                    runs=[
                        _make_run(source_run_id="run-999", source_rev=1),
                        _make_run(source_rev=2, status_reason="tampered"),
                    ]
                ),
                now_utc=t2,
            )
        # Verify atomic rollback: run-999 was NOT committed.
        assert (
            store.get_run(
                workspace_id="ws-primary",
                project_id="proj-alpha",
                source_incarnation="inc-laptop-a",
                source_run_id="run-999",
            )
            is None
        )

        with pytest.raises(TelemetryRevisionConflictError):
            store.ingest_batch(
                _make_batch(steps=[_make_step(source_rev=2, detail="tampered-step")]),
                now_utc=t2,
            )

        with pytest.raises(TelemetryRevisionConflictError):
            store.ingest_batch(
                _make_batch(findings=[_make_finding(source_rev=2, title="tampered-finding")]),
                now_utc=t2,
            )

        # Higher source_rev -> accepted and updates row + emits changes.
        res_v3 = store.ingest_batch(
            _make_batch(
                runs=[
                    _make_run(
                        source_rev=3,
                        updated_at="2026-12-20T10:02:55Z",
                        status_reason="reviewing",
                        phase=RunPhase.IN_REVIEW,
                    )
                ],
                steps=[_make_step(source_rev=3, detail="updated detail")],
                findings=[_make_finding(source_rev=3, title="updated title")],
            ),
            now_utc=t2,
        )
        assert res_v3.accepted_runs == 1
        assert res_v3.accepted_steps == 1
        assert res_v3.accepted_findings == 1
        assert res_v3.changes_recorded == 3
        assert len(store.list_changes_since(0)) == 6
        updated_run = store.get_run(
            workspace_id="ws-primary",
            project_id="proj-alpha",
            source_incarnation="inc-laptop-a",
            source_run_id="run-001",
        )
        assert updated_run is not None
        assert updated_run.phase == RunPhase.IN_REVIEW
        assert updated_run.last_heartbeat_at == "2026-12-20T10:03:00Z"


def test_step_seq_ordering_and_orphan_cross_project_rejection(tmp_path: Path) -> None:
    now = datetime(2026, 12, 20, 10, 1, 30, tzinfo=UTC)
    with open_telemetry_hub_store(tmp_path) as store:
        store.ingest_batch(
            _make_batch(
                project_id="proj-alpha",
                runs=[_make_run(source_run_id="run-001", source_rev=1)],
                steps=[
                    _make_step(step_id="step-c", seq=3, source_rev=1),
                    _make_step(step_id="step-a", seq=1, source_rev=1),
                    _make_step(step_id="step-b", seq=2, source_rev=1),
                ],
            ),
            now_utc=now,
        )
        steps = store.list_steps(
            workspace_id="ws-primary",
            project_id="proj-alpha",
            source_incarnation="inc-laptop-a",
            source_run_id="run-001",
        )
        assert [s.step_id for s in steps] == ["step-a", "step-b", "step-c"]
        assert [s.seq for s in steps] == [1, 2, 3]

        # Missing parent run -> TelemetryOrphanReferenceError + zero partial writes.
        with pytest.raises(TelemetryOrphanReferenceError):
            store.ingest_batch(
                _make_batch(
                    project_id="proj-alpha",
                    runs=[_make_run(source_run_id="run-002", source_rev=1)],
                    steps=[_make_step(source_run_id="run-missing", step_id="step-x", seq=1)],
                ),
                now_utc=now,
            )
        assert (
            store.get_run(
                workspace_id="ws-primary",
                project_id="proj-alpha",
                source_incarnation="inc-laptop-a",
                source_run_id="run-002",
            )
            is None
        )

        # Cross-project child reference -> rejected even though run-001 exists in proj-alpha!
        with pytest.raises(TelemetryOrphanReferenceError):
            store.ingest_batch(
                _make_batch(
                    project_id="proj-beta",
                    findings=[_make_finding(source_run_id="run-001", finding_id="finding-x")],
                ),
                now_utc=now,
            )
        assert (
            store.list_findings(
                workspace_id="ws-primary",
                project_id="proj-beta",
                source_incarnation="inc-laptop-a",
                source_run_id="run-001",
            )
            == []
        )

        # Cross-incarnation child reference -> rejected as well.
        with pytest.raises(TelemetryOrphanReferenceError):
            store.ingest_batch(
                _make_batch(
                    project_id="proj-alpha",
                    source_incarnation="inc-laptop-b",
                    steps=[_make_step(source_run_id="run-001", step_id="step-y", seq=1)],
                ),
                now_utc=now,
            )


def test_source_status_rev_monotonicity(tmp_path: Path) -> None:
    now = datetime(2026, 12, 20, 10, 1, 30, tzinfo=UTC)
    with open_telemetry_hub_store(tmp_path) as store:
        # Rev 2 reports coverage_gap=True -> recorded + change emitted.
        r1 = store.ingest_batch(
            _make_batch(source_status_rev=2, coverage_gap=True),
            now_utc=now,
        )
        assert r1.changes_recorded == 1
        statuses = store.list_source_statuses(workspace_id="ws-primary", project_id="proj-alpha")
        assert len(statuses) == 1
        assert statuses[0].source_status_rev == 2
        assert statuses[0].coverage_gap is True

        # Delayed older rev 1 with coverage_gap=False MUST NOT clear coverage_gap!
        r2 = store.ingest_batch(
            _make_batch(source_status_rev=1, coverage_gap=False),
            now_utc=now + timedelta(seconds=5),
        )
        assert r2.changes_recorded == 0
        statuses = store.list_source_statuses(workspace_id="ws-primary", project_id="proj-alpha")
        assert statuses[0].source_status_rev == 2
        assert statuses[0].coverage_gap is True

        # Identical rev 2 + coverage_gap=True -> no-op.
        r3 = store.ingest_batch(
            _make_batch(source_status_rev=2, coverage_gap=True),
            now_utc=now + timedelta(seconds=10),
        )
        assert r3.changes_recorded == 0

        # Divergent coverage_gap at same rev 2 -> conflict.
        with pytest.raises(TelemetryRevisionConflictError):
            store.ingest_batch(
                _make_batch(source_status_rev=2, coverage_gap=False),
                now_utc=now + timedelta(seconds=15),
            )

        # Newer rev 3 clears coverage_gap=False -> accepted + change emitted.
        r4 = store.ingest_batch(
            _make_batch(source_status_rev=3, coverage_gap=False),
            now_utc=now + timedelta(seconds=20),
        )
        assert r4.changes_recorded == 1
        statuses = store.list_source_statuses(workspace_id="ws-primary", project_id="proj-alpha")
        assert statuses[0].source_status_rev == 3
        assert statuses[0].coverage_gap is False


def test_per_active_run_heartbeat_freshness_and_replayed_history(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 20, 10, 1, 30, tzinfo=UTC)
    t1 = t0 + timedelta(seconds=60)
    t2 = t1 + timedelta(seconds=60)

    with open_telemetry_hub_store(tmp_path, freshness_window_sec=180) as store:
        run_a = _make_run(
            source_run_id="run-a",
            phase=RunPhase.CODING,
            updated_at="2026-12-20T10:01:20Z",
        )
        run_b = _make_run(
            source_run_id="run-b",
            phase=RunPhase.IN_REVIEW,
            updated_at="2026-12-20T10:01:25Z",
        )
        # Replayed historical transient run from 2 hours ago: must NOT get fresh last_heartbeat_at!
        run_historical = _make_run(
            source_run_id="run-hist",
            phase=RunPhase.CODING,
            started_at="2026-12-20T08:00:00Z",
            updated_at="2026-12-20T08:01:00Z",
        )
        run_merged = _make_run(
            source_run_id="run-merged",
            phase=RunPhase.MERGED,
            updated_at="2026-12-20T10:01:25Z",
            finished_at="2026-12-20T10:01:25Z",
        )

        store.ingest_batch(
            _make_batch(runs=[run_a, run_b, run_historical, run_merged]),
            now_utc=t0,
        )

        got_a = store.get_run(
            workspace_id="ws-primary",
            project_id="proj-alpha",
            source_incarnation="inc-laptop-a",
            source_run_id="run-a",
        )
        got_b = store.get_run(
            workspace_id="ws-primary",
            project_id="proj-alpha",
            source_incarnation="inc-laptop-a",
            source_run_id="run-b",
        )
        got_hist = store.get_run(
            workspace_id="ws-primary",
            project_id="proj-alpha",
            source_incarnation="inc-laptop-a",
            source_run_id="run-hist",
        )
        got_merged = store.get_run(
            workspace_id="ws-primary",
            project_id="proj-alpha",
            source_incarnation="inc-laptop-a",
            source_run_id="run-merged",
        )
        assert got_a is not None and got_a.last_heartbeat_at == "2026-12-20T10:01:30Z"
        assert got_b is not None and got_b.last_heartbeat_at == "2026-12-20T10:01:30Z"
        assert got_hist is not None and got_hist.last_heartbeat_at is None
        assert got_merged is not None and got_merged.last_heartbeat_at is None

        # Healthy host sends heartbeat_seq=5 reporting ONLY run-b (+ terminal run-merged).
        # Crashed run-a MUST NOT be refreshed!
        hb1 = store.record_heartbeat(
            TelemetryHeartbeatRequest(
                workspace_id="ws-primary",
                project_id="proj-alpha",
                source_incarnation="inc-laptop-a",
                source_host="laptop-a",
                heartbeat_seq=5,
                active_run_ids=["run-b", "run-merged"],
            ),
            now_utc=t1,
        )
        assert hb1.applied is True
        assert hb1.refreshed_runs == 1
        assert hb1.heartbeat_seq == 5

        got_a = store.get_run(
            workspace_id="ws-primary",
            project_id="proj-alpha",
            source_incarnation="inc-laptop-a",
            source_run_id="run-a",
        )
        got_b = store.get_run(
            workspace_id="ws-primary",
            project_id="proj-alpha",
            source_incarnation="inc-laptop-a",
            source_run_id="run-b",
        )
        got_merged = store.get_run(
            workspace_id="ws-primary",
            project_id="proj-alpha",
            source_incarnation="inc-laptop-a",
            source_run_id="run-merged",
        )
        assert got_a is not None and got_a.last_heartbeat_at == "2026-12-20T10:01:30Z"
        assert got_b is not None and got_b.last_heartbeat_at == "2026-12-20T10:02:30Z"
        assert got_merged is not None and got_merged.last_heartbeat_at is None

        # Delayed/out-of-order heartbeat (seq <= 5) MUST NOT revive run-a!
        hb_stale = store.record_heartbeat(
            TelemetryHeartbeatRequest(
                workspace_id="ws-primary",
                project_id="proj-alpha",
                source_incarnation="inc-laptop-a",
                source_host="laptop-a",
                heartbeat_seq=5,
                active_run_ids=["run-a"],
            ),
            now_utc=t2,
        )
        assert hb_stale.applied is False
        assert hb_stale.refreshed_runs == 0

        hb_older = store.record_heartbeat(
            TelemetryHeartbeatRequest(
                workspace_id="ws-primary",
                project_id="proj-alpha",
                source_incarnation="inc-laptop-a",
                source_host="laptop-a",
                heartbeat_seq=3,
                active_run_ids=["run-a"],
            ),
            now_utc=t2,
        )
        assert hb_older.applied is False
        assert hb_older.refreshed_runs == 0

        got_a = store.get_run(
            workspace_id="ws-primary",
            project_id="proj-alpha",
            source_incarnation="inc-laptop-a",
            source_run_id="run-a",
        )
        assert got_a is not None and got_a.last_heartbeat_at == "2026-12-20T10:01:30Z"


def test_hub_changes_bounded_trim_to_2000_rows(tmp_path: Path) -> None:
    now = datetime(2026, 12, 20, 10, 1, 30, tzinfo=UTC)
    with open_telemetry_hub_store(tmp_path) as store:
        runs = [
            _make_run(
                source_run_id=f"run-{idx:04d}",
                spec_id=f"FEAT-{idx:04d}",
                phase=RunPhase.MERGED,
                finished_at="2026-12-20T10:01:00Z",
                source_rev=1,
            )
            for idx in range(1, 2051)
        ]
        # Ingest in chunks to exercise trimming across writes.
        for start in range(0, len(runs), 500):
            store.ingest_batch(_make_batch(runs=runs[start : start + 500]), now_utc=now)

        changes = store.list_changes_since(0)
        assert len(changes) == 2000
        assert changes[0].seq == 51
        assert changes[-1].seq == 2050


def test_retention_pruning_terminal_abandoned_and_anti_resurrection(tmp_path: Path) -> None:
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    old_ts = "2026-08-01T10:00:00Z"
    recent_ts = "2026-12-20T11:59:00Z"
    cutoff_iso = "2026-09-20T00:00:00Z"
    abandoned_cutoff_iso = "2026-10-01T00:00:00Z"

    with open_telemetry_hub_store(tmp_path) as store:
        old_terminal = _make_run(
            source_run_id="run-old-term",
            phase=RunPhase.MERGED,
            started_at=old_ts,
            updated_at=old_ts,
            finished_at=old_ts,
            source_rev=4,
        )
        recent_terminal = _make_run(
            source_run_id="run-new-term",
            phase=RunPhase.MERGED,
            started_at=recent_ts,
            updated_at=recent_ts,
            finished_at=recent_ts,
            source_rev=1,
        )
        abandoned_transient = _make_run(
            source_run_id="run-abandoned",
            phase=RunPhase.CODING,
            started_at=old_ts,
            updated_at=old_ts,
            source_rev=2,
        )
        live_transient = _make_run(
            source_run_id="run-live",
            phase=RunPhase.CODING,
            started_at=recent_ts,
            updated_at=recent_ts,
            source_rev=1,
        )

        store.ingest_batch(
            _make_batch(
                runs=[old_terminal, recent_terminal, abandoned_transient, live_transient],
                steps=[
                    _make_step(source_run_id="run-old-term", step_id="step-old-1", seq=1),
                    _make_step(source_run_id="run-abandoned", step_id="step-ab-1", seq=1),
                    _make_step(source_run_id="run-live", step_id="step-live-1", seq=1),
                ],
                findings=[
                    _make_finding(source_run_id="run-old-term", finding_id="find-old-1"),
                    _make_finding(source_run_id="run-abandoned", finding_id="find-ab-1"),
                ],
            ),
            now_utc=now,
        )

        prune_res = store.prune_before(cutoff_iso, abandoned_cutoff_iso, now_utc=now)
        assert prune_res.pruned_terminal_runs == 1
        assert prune_res.pruned_abandoned_runs == 1
        assert prune_res.pruned_steps == 2
        assert prune_res.pruned_findings == 2
        assert prune_res.tombstones_recorded == 2

        remaining_ids = {r.source_run_id for r in store.list_runs()}
        assert remaining_ids == {"run-new-term", "run-live"}
        assert (
            store.list_steps(
                workspace_id="ws-primary",
                project_id="proj-alpha",
                source_incarnation="inc-laptop-a",
                source_run_id="run-old-term",
            )
            == []
        )
        assert (
            store.list_findings(
                workspace_id="ws-primary",
                project_id="proj-alpha",
                source_incarnation="inc-laptop-a",
                source_run_id="run-abandoned",
            )
            == []
        )

        changes_before_replay = store.list_changes_since(0)
        assert changes_before_replay[-1].kind == "retention_prune"

        # Anti-resurrection: replaying pruned runs + children + unseen pre-floor history is ignored.
        unseen_ancient = _make_run(
            source_run_id="run-unseen-ancient",
            phase=RunPhase.ABORTED,
            started_at="2026-07-01T00:00:00Z",
            updated_at="2026-07-01T01:00:00Z",
            finished_at="2026-07-01T01:00:00Z",
            source_rev=1,
        )
        replay_res = store.ingest_batch(
            _make_batch(
                runs=[old_terminal, abandoned_transient, unseen_ancient],
                steps=[
                    _make_step(source_run_id="run-old-term", step_id="step-old-1", seq=1),
                    _make_step(source_run_id="run-unseen-ancient", step_id="step-anc-1", seq=1),
                ],
                findings=[
                    _make_finding(source_run_id="run-abandoned", finding_id="find-ab-1"),
                ],
            ),
            now_utc=now + timedelta(minutes=5),
        )
        assert replay_res.accepted_runs == 0
        assert replay_res.ignored_runs == 3
        assert replay_res.ignored_steps == 2
        assert replay_res.ignored_findings == 1
        assert replay_res.changes_recorded == 0
        assert {r.source_run_id for r in store.list_runs()} == {"run-new-term", "run-live"}
        assert len(store.list_changes_since(0)) == len(changes_before_replay)


def test_pre_floor_unseen_run_persists_tombstone_for_cross_batch_children(tmp_path: Path) -> None:
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    old_ts = "2026-07-01T00:00:00Z"
    recent_ts = "2026-12-20T11:59:00Z"

    with open_telemetry_hub_store(tmp_path) as store:
        # Establish prune floors via retention pruning.
        store.prune_before(
            "2026-09-20T00:00:00Z",
            "2026-10-01T00:00:00Z",
            now_utc=now,
        )

        # Batch 1 ships only the unseen pre-floor historical run (children split to Batch 2).
        unseen_hist_run = _make_run(
            source_run_id="run-hist-split",
            phase=RunPhase.MERGED,
            started_at=old_ts,
            updated_at=old_ts,
            finished_at=old_ts,
            source_rev=1,
        )
        res_b1 = store.ingest_batch(
            _make_batch(runs=[unseen_hist_run]),
            now_utc=now + timedelta(seconds=10),
        )
        assert res_b1.accepted_runs == 0
        assert res_b1.ignored_runs == 1
        assert res_b1.changes_recorded == 0

        # Batch 2 ships the split children for `run-hist-split` alongside a valid current run.
        valid_run = _make_run(
            source_run_id="run-valid-b2",
            phase=RunPhase.CODING,
            started_at=recent_ts,
            updated_at=recent_ts,
            source_rev=1,
        )
        res_b2 = store.ingest_batch(
            _make_batch(
                runs=[valid_run],
                steps=[
                    _make_step(source_run_id="run-hist-split", step_id="step-hist-1", seq=1),
                    _make_step(source_run_id="run-valid-b2", step_id="step-valid-1", seq=1),
                ],
                findings=[
                    _make_finding(source_run_id="run-hist-split", finding_id="find-hist-1"),
                    _make_finding(source_run_id="run-valid-b2", finding_id="find-valid-1"),
                ],
            ),
            now_utc=now + timedelta(seconds=20),
        )
        assert res_b2.accepted_runs == 1
        assert res_b2.accepted_steps == 1
        assert res_b2.accepted_findings == 1
        assert res_b2.ignored_steps == 1
        assert res_b2.ignored_findings == 1
        assert res_b2.changes_recorded == 3

        assert [r.source_run_id for r in store.list_runs()] == ["run-valid-b2"]
        assert (
            store.list_steps(
                workspace_id="ws-primary",
                project_id="proj-alpha",
                source_incarnation="inc-laptop-a",
                source_run_id="run-hist-split",
            )
            == []
        )
        assert (
            len(
                store.list_steps(
                    workspace_id="ws-primary",
                    project_id="proj-alpha",
                    source_incarnation="inc-laptop-a",
                    source_run_id="run-valid-b2",
                )
            )
            == 1
        )

        # Higher-rev pre-floor update advances tombstone and remains ignored.
        res_b3 = store.ingest_batch(
            _make_batch(
                runs=[
                    _make_run(
                        source_run_id="run-hist-split",
                        phase=RunPhase.MERGED,
                        started_at=old_ts,
                        updated_at=old_ts,
                        finished_at=old_ts,
                        source_rev=2,
                    )
                ]
            ),
            now_utc=now + timedelta(seconds=30),
        )
        assert res_b3.ignored_runs == 1
        assert res_b3.changes_recorded == 0

        # Stale out-of-order replay for an existing live run does not write a tombstone.
        res_live_v2 = store.ingest_batch(
            _make_batch(
                runs=[
                    _make_run(
                        source_run_id="run-valid-b2",
                        phase=RunPhase.CODING,
                        started_at=recent_ts,
                        updated_at=recent_ts,
                        source_rev=2,
                        status_reason="live-v2",
                    )
                ]
            ),
            now_utc=now + timedelta(seconds=35),
        )
        assert res_live_v2.accepted_runs == 1

        res_stale_live = store.ingest_batch(
            _make_batch(
                runs=[
                    _make_run(
                        source_run_id="run-valid-b2",
                        phase=RunPhase.CODING,
                        started_at=old_ts,
                        updated_at=old_ts,
                        source_rev=1,
                        status_reason="stale-v1",
                    )
                ],
                steps=[_make_step(source_run_id="run-valid-b2", step_id="step-valid-2", seq=2)],
            ),
            now_utc=now + timedelta(seconds=40),
        )
        assert res_stale_live.ignored_runs == 1
        assert res_stale_live.accepted_steps == 1

        # Genuinely unknown parent still fails with TelemetryOrphanReferenceError.
        with pytest.raises(TelemetryOrphanReferenceError):
            store.ingest_batch(
                _make_batch(
                    steps=[_make_step(source_run_id="run-never-seen", step_id="step-x", seq=1)]
                ),
                now_utc=now + timedelta(seconds=45),
            )
