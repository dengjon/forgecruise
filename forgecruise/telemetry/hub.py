"""Isolated SQLite WAL telemetry replica store (`telemetry_hub.db`)."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from forgecruise.models import (
    FindingDelta,
    FindingDisposition,
    FindingSeverity,
    NeedsHumanGate,
    RunPhase,
    RunStage,
    StepKind,
    StepStatus,
)
from forgecruise.projections import parse_iso_utc
from forgecruise.store import enable_sqlite_wal_mode
from forgecruise.telemetry.models import (
    MAX_HUB_CHANGES,
    ExportedRun,
    HubChangeRecord,
    RemoteFindingRecord,
    RemoteRunRecord,
    RemoteStepRecord,
    SourceStatusRecord,
    TelemetryBatchRequest,
    TelemetryBatchResult,
    TelemetryEntityKind,
    TelemetryHeartbeatRequest,
    TelemetryHeartbeatResult,
    TelemetryPruneResult,
    canonical_entity_hash,
    make_run_uid,
    telemetry_hub_db_path,
)

LATEST_HUB_SCHEMA_VERSION = 1
DEFAULT_FRESHNESS_WINDOW_SEC = 180

_TRANSIENT_PHASE_VALUES: tuple[str, ...] = tuple(
    phase.value for phase in RunPhase if phase.is_transient
)


class TelemetryHubError(RuntimeError):
    """Base error raised by `SQLiteTelemetryHubStore`."""


class TelemetrySchemaVersionError(TelemetryHubError):
    """Raised when `telemetry_hub.db` has an unknown future `PRAGMA user_version`."""


class TelemetryRevisionConflictError(TelemetryHubError):
    """Raised when an incoming telemetry record reuses `source_rev` with a divergent payload."""


class TelemetryOrphanReferenceError(TelemetryHubError):
    """Raised when an incoming step or finding references a missing or cross-project parent run."""


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_now_utc(now_utc: datetime | str | None) -> tuple[datetime, str]:
    if now_utc is None:
        dt = datetime.now(UTC)
        return dt, _format_utc_iso(dt)
    if isinstance(now_utc, str):
        parsed = parse_iso_utc(now_utc)
        if parsed is None:
            raise ValueError(f"Invalid UTC timestamp: {now_utc!r}")
        return parsed, _format_utc_iso(parsed)
    aware = now_utc.replace(tzinfo=UTC) if now_utc.tzinfo is None else now_utc.astimezone(UTC)
    return aware, _format_utc_iso(aware)


def _pick_newer_dt(first: str | None, second: str | None) -> str | None:
    if not first:
        return second
    if not second:
        return first
    first_dt = parse_iso_utc(first)
    second_dt = parse_iso_utc(second)
    if first_dt is not None and second_dt is not None:
        return second if second_dt > first_dt else first
    return second if second > first else first


_HUB_SCHEMA_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS remote_runs (
        workspace_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        source_incarnation TEXT NOT NULL,
        source_run_id TEXT NOT NULL,
        source_host TEXT NOT NULL,
        spec_id TEXT NOT NULL,
        spec_sha TEXT,
        phase TEXT NOT NULL,
        stage TEXT NOT NULL,
        branch_name TEXT NOT NULL,
        target_branch TEXT NOT NULL,
        base_sha TEXT,
        head_sha TEXT,
        merge_sha TEXT,
        autofix_round INTEGER NOT NULL DEFAULT 0,
        max_autofix_rounds INTEGER NOT NULL DEFAULT 2,
        pr_number INTEGER,
        pr_url TEXT,
        pr_approved INTEGER NOT NULL DEFAULT 0,
        needs_human_gate TEXT,
        had_human_intervention INTEGER NOT NULL DEFAULT 0,
        status_reason TEXT NOT NULL DEFAULT '',
        executor_host TEXT,
        ade_provider TEXT,
        ade_workspace_ref TEXT,
        coding_session_ref TEXT,
        lessons_used_json TEXT NOT NULL DEFAULT '[]',
        changed_files_json TEXT NOT NULL DEFAULT '[]',
        coding_ms INTEGER NOT NULL DEFAULT 0,
        review_ms INTEGER NOT NULL DEFAULT 0,
        autofix_ms INTEGER NOT NULL DEFAULT 0,
        verify_ms INTEGER NOT NULL DEFAULT 0,
        parent_source_incarnation TEXT,
        parent_run_id TEXT,
        imported_coding_ms INTEGER NOT NULL DEFAULT 0,
        imported_autofix_ms INTEGER NOT NULL DEFAULT 0,
        started_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        finished_at TEXT,
        source_rev INTEGER NOT NULL,
        canonical_hash TEXT NOT NULL,
        last_heartbeat_at TEXT,
        ingested_at TEXT NOT NULL,
        PRIMARY KEY (workspace_id, project_id, source_incarnation, source_run_id)
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_remote_runs_proj_spec "
        "ON remote_runs(workspace_id, project_id, spec_id, started_at DESC)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_remote_runs_phase "
        "ON remote_runs(workspace_id, project_id, phase)"
    ),
    """
    CREATE TABLE IF NOT EXISTS remote_timeline_steps (
        workspace_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        source_incarnation TEXT NOT NULL,
        source_run_id TEXT NOT NULL,
        step_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        round_num INTEGER NOT NULL,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        output_excerpt TEXT NOT NULL DEFAULT '',
        duration_ms INTEGER NOT NULL DEFAULT 0,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        source_rev INTEGER NOT NULL,
        canonical_hash TEXT NOT NULL,
        ingested_at TEXT NOT NULL,
        PRIMARY KEY (workspace_id, project_id, source_incarnation, source_run_id, step_id),
        FOREIGN KEY (workspace_id, project_id, source_incarnation, source_run_id)
            REFERENCES remote_runs(workspace_id, project_id, source_incarnation, source_run_id)
            ON DELETE CASCADE
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_remote_steps_order "
        "ON remote_timeline_steps("
        "workspace_id, project_id, source_incarnation, source_run_id, seq ASC, step_id ASC"
        ")"
    ),
    """
    CREATE TABLE IF NOT EXISTS remote_review_findings (
        workspace_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        source_incarnation TEXT NOT NULL,
        source_run_id TEXT NOT NULL,
        finding_id TEXT NOT NULL,
        origin_finding_id TEXT,
        round_num INTEGER NOT NULL,
        severity TEXT NOT NULL,
        category TEXT NOT NULL,
        title TEXT NOT NULL,
        file_path TEXT,
        line INTEGER,
        detail TEXT NOT NULL DEFAULT '',
        evidence_trace TEXT NOT NULL DEFAULT '',
        spec_clause TEXT,
        disposition TEXT NOT NULL DEFAULT 'active',
        disposition_reason TEXT NOT NULL DEFAULT '',
        delta TEXT,
        diff_excerpt TEXT NOT NULL DEFAULT '',
        source_rev INTEGER NOT NULL,
        canonical_hash TEXT NOT NULL,
        ingested_at TEXT NOT NULL,
        PRIMARY KEY (workspace_id, project_id, source_incarnation, source_run_id, finding_id),
        FOREIGN KEY (workspace_id, project_id, source_incarnation, source_run_id)
            REFERENCES remote_runs(workspace_id, project_id, source_incarnation, source_run_id)
            ON DELETE CASCADE
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_remote_findings_order "
        "ON remote_review_findings("
        "workspace_id, project_id, source_incarnation, source_run_id, round_num ASC, finding_id ASC"
        ")"
    ),
    """
    CREATE TABLE IF NOT EXISTS hub_changes (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id TEXT NOT NULL,
        spec_id TEXT,
        run_uid TEXT,
        kind TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS source_status (
        workspace_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        source_incarnation TEXT NOT NULL,
        source_host TEXT NOT NULL,
        source_status_rev INTEGER NOT NULL DEFAULT -1,
        coverage_gap INTEGER NOT NULL DEFAULT 0,
        last_heartbeat_seq INTEGER,
        last_heartbeat_at TEXT,
        last_ingested_at TEXT NOT NULL,
        PRIMARY KEY (workspace_id, project_id, source_incarnation)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pruned_run_tombstones (
        workspace_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        source_incarnation TEXT NOT NULL,
        source_run_id TEXT NOT NULL,
        pruned_max_source_rev INTEGER NOT NULL,
        pruned_at TEXT NOT NULL,
        PRIMARY KEY (workspace_id, project_id, source_incarnation, source_run_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS hub_prune_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        terminal_cutoff_iso TEXT,
        abandoned_cutoff_iso TEXT,
        updated_at TEXT NOT NULL
    )
    """,
)


class SQLiteTelemetryHubStore:
    """Thread-safe isolated SQLite WAL store for replicated telemetry runs, steps, and findings."""

    def __init__(
        self,
        db_path: Path,
        *,
        read_only: bool = False,
        freshness_window_sec: int = DEFAULT_FRESHNESS_WINDOW_SEC,
        max_hub_changes: int = MAX_HUB_CHANGES,
    ) -> None:
        self.db_path = db_path
        self.read_only = read_only
        self.freshness_window_sec = freshness_window_sec
        self.max_hub_changes = max(1, max_hub_changes)
        self._lock = threading.RLock()
        self._tx_depth = 0
        self._conn: sqlite3.Connection | None = None
        self._schema_ready = False

        if read_only:
            if not self.db_path.is_file():
                # Zero DDL/writes and graceful empty read fallback when DB does not yet exist.
                return
            uri = f"{self.db_path.expanduser().resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(
                uri,
                uri=True,
                check_same_thread=False,
                isolation_level=None,
            )
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout=5000;")
                conn.execute("PRAGMA query_only=ON;")
                version = self._read_user_version(conn)
                if version > LATEST_HUB_SCHEMA_VERSION:
                    raise TelemetrySchemaVersionError(
                        f"Telemetry hub database {self.db_path} uses unsupported schema version "
                        f"{version} (maximum supported: {LATEST_HUB_SCHEMA_VERSION}). "
                        "Upgrade ForgeCruise to read this telemetry hub."
                    )
                self._conn = conn
                self._schema_ready = version >= 1
            except BaseException:
                conn.close()
                raise
        else:
            if str(self.db_path) != ":memory:":
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self.db_path),
                check_same_thread=False,
                isolation_level=None,
            )
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout=5000;")
                if str(self.db_path) != ":memory:":
                    enable_sqlite_wal_mode(conn)
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute("PRAGMA foreign_keys=ON;")
                version = self._read_user_version(conn)
                if version > LATEST_HUB_SCHEMA_VERSION:
                    raise TelemetrySchemaVersionError(
                        f"Telemetry hub database {self.db_path} uses unsupported schema version "
                        f"{version} (maximum supported: {LATEST_HUB_SCHEMA_VERSION}). "
                        "Upgrade ForgeCruise before opening this telemetry hub."
                    )
                self._conn = conn
                self._migrate_schema()
                self._schema_ready = True
            except BaseException:
                conn.close()
                self._conn = None
                raise

    @staticmethod
    def _read_user_version(conn: sqlite3.Connection) -> int:
        row = conn.execute("PRAGMA user_version;").fetchone()
        return int(row[0]) if row else 0

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise sqlite3.OperationalError("Telemetry hub database connection is not open")
        return self._conn

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        if self.read_only:
            raise sqlite3.OperationalError(
                "Cannot execute write transaction on read-only telemetry hub store"
            )
        with self._lock:
            conn = self._require_conn()
            is_outer = self._tx_depth == 0
            if is_outer:
                conn.execute("BEGIN IMMEDIATE")
            self._tx_depth += 1
            try:
                yield conn
                if is_outer and conn.in_transaction:
                    conn.execute("COMMIT")
            except BaseException:
                self._tx_depth -= 1
                if is_outer and conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            else:
                self._tx_depth -= 1

    def _migrate_schema(self) -> None:
        with self._lock:
            conn = self._require_conn()
            version = self._read_user_version(conn)
            if version > LATEST_HUB_SCHEMA_VERSION:
                raise TelemetrySchemaVersionError(
                    f"Telemetry hub database {self.db_path} uses unsupported schema version "
                    f"{version} (maximum supported: {LATEST_HUB_SCHEMA_VERSION}). "
                    "Upgrade ForgeCruise before opening this telemetry hub."
                )
            if version == LATEST_HUB_SCHEMA_VERSION:
                return

        with self._write_tx() as conn:
            version = self._read_user_version(conn)
            if version > LATEST_HUB_SCHEMA_VERSION:
                raise TelemetrySchemaVersionError(
                    f"Telemetry hub database {self.db_path} uses unsupported schema version "
                    f"{version} (maximum supported: {LATEST_HUB_SCHEMA_VERSION})."
                )
            if version < 1:
                for stmt in _HUB_SCHEMA_DDL:
                    conn.execute(stmt)
                conn.execute(f"PRAGMA user_version = {LATEST_HUB_SCHEMA_VERSION};")

    def schema_version(self) -> int:
        """Return current SQLite `PRAGMA user_version`, or 0 when missing in read-only mode."""
        with self._lock:
            if self._conn is None:
                return 0
            return self._read_user_version(self._conn)

    def journal_mode(self) -> str:
        """Return active SQLite journal mode, or empty string when missing in read-only mode."""
        with self._lock:
            if self._conn is None:
                return ""
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def close(self) -> None:
        """Close the underlying SQLite connection if open."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> SQLiteTelemetryHubStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Internal write helpers
    # ------------------------------------------------------------------

    def _record_hub_change_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        project_id: str,
        spec_id: str | None,
        run_uid: str | None,
        kind: str,
        created_at: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO hub_changes (project_id, spec_id, run_uid, kind, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (project_id, spec_id, run_uid, kind, created_at),
        )

    def _trim_hub_changes_in_tx(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            DELETE FROM hub_changes
            WHERE seq <= (
                SELECT seq FROM hub_changes
                ORDER BY seq DESC
                LIMIT 1 OFFSET ?
            )
            """,
            (self.max_hub_changes,),
        )

    def _upsert_pruned_tombstone_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        workspace_id: str,
        project_id: str,
        source_incarnation: str,
        source_run_id: str,
        pruned_max_source_rev: int,
        pruned_at: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO pruned_run_tombstones (
                workspace_id, project_id, source_incarnation, source_run_id,
                pruned_max_source_rev, pruned_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(workspace_id, project_id, source_incarnation, source_run_id)
            DO UPDATE SET
                pruned_max_source_rev = MAX(
                    pruned_run_tombstones.pruned_max_source_rev,
                    excluded.pruned_max_source_rev
                ),
                pruned_at = excluded.pruned_at
            """,
            (
                workspace_id,
                project_id,
                source_incarnation,
                source_run_id,
                pruned_max_source_rev,
                pruned_at,
            ),
        )

    def _load_prune_floors_in_tx(
        self, conn: sqlite3.Connection
    ) -> tuple[datetime | None, datetime | None]:
        row = conn.execute(
            "SELECT terminal_cutoff_iso, abandoned_cutoff_iso FROM hub_prune_state WHERE id = 1"
        ).fetchone()
        if row is None:
            return None, None
        return (
            parse_iso_utc(row["terminal_cutoff_iso"]),
            parse_iso_utc(row["abandoned_cutoff_iso"]),
        )

    def _is_below_prune_floor(
        self,
        run: ExportedRun,
        terminal_floor: datetime | None,
        abandoned_floor: datetime | None,
    ) -> bool:
        if run.phase.is_transient:
            if abandoned_floor is None:
                return False
            updated_dt = parse_iso_utc(run.updated_at)
            return updated_dt is not None and updated_dt < abandoned_floor
        if terminal_floor is None:
            return False
        effective_dt = parse_iso_utc(run.finished_at or run.updated_at)
        return effective_dt is not None and effective_dt < terminal_floor

    def _is_freshly_live_run(
        self,
        run: ExportedRun,
        now_dt: datetime,
        freshness_window_sec: int,
    ) -> bool:
        if not run.phase.is_transient:
            return False
        updated_dt = parse_iso_utc(run.updated_at)
        if updated_dt is None:
            return False
        age_sec = (now_dt - updated_dt).total_seconds()
        return age_sec <= float(freshness_window_sec)

    # ------------------------------------------------------------------
    # Atomic Batch Ingestion, Heartbeat & Retention Pruning
    # ------------------------------------------------------------------

    def ingest_batch(
        self,
        req: TelemetryBatchRequest,
        *,
        now_utc: datetime | str | None = None,
        freshness_window_sec: int | None = None,
    ) -> TelemetryBatchResult:
        """Atomically ingest a `TelemetryBatchRequest` with strict monotonicity and idempotency."""
        now_dt, now_iso = _resolve_now_utc(now_utc)
        eff_freshness = (
            self.freshness_window_sec if freshness_window_sec is None else freshness_window_sec
        )
        result = TelemetryBatchResult()

        with self._write_tx() as conn:
            terminal_floor, abandoned_floor = self._load_prune_floors_in_tx(conn)
            changes_recorded = 0
            pruned_runs_in_batch: set[str] = set()

            # 1. Source status (monotonic source_status_rev).
            status_row = conn.execute(
                """
                SELECT source_status_rev, coverage_gap
                FROM source_status
                WHERE workspace_id = ? AND project_id = ? AND source_incarnation = ?
                """,
                (req.workspace_id, req.project_id, req.source_incarnation),
            ).fetchone()

            if status_row is None:
                conn.execute(
                    """
                    INSERT INTO source_status (
                        workspace_id, project_id, source_incarnation, source_host,
                        source_status_rev, coverage_gap, last_heartbeat_seq,
                        last_heartbeat_at, last_ingested_at
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?)
                    """,
                    (
                        req.workspace_id,
                        req.project_id,
                        req.source_incarnation,
                        req.source_host,
                        req.source_status_rev,
                        int(req.coverage_gap),
                        now_iso,
                    ),
                )
                if req.coverage_gap:
                    self._record_hub_change_in_tx(
                        conn,
                        project_id=req.project_id,
                        spec_id=None,
                        run_uid=None,
                        kind="source_status",
                        created_at=now_iso,
                    )
                    changes_recorded += 1
            else:
                existing_status_rev = int(status_row["source_status_rev"])
                existing_gap = bool(status_row["coverage_gap"])
                if req.source_status_rev > existing_status_rev:
                    conn.execute(
                        """
                        UPDATE source_status
                        SET source_host = ?,
                            source_status_rev = ?,
                            coverage_gap = ?,
                            last_ingested_at = ?
                        WHERE workspace_id = ? AND project_id = ? AND source_incarnation = ?
                        """,
                        (
                            req.source_host,
                            req.source_status_rev,
                            int(req.coverage_gap),
                            now_iso,
                            req.workspace_id,
                            req.project_id,
                            req.source_incarnation,
                        ),
                    )
                    if bool(req.coverage_gap) != existing_gap:
                        self._record_hub_change_in_tx(
                            conn,
                            project_id=req.project_id,
                            spec_id=None,
                            run_uid=None,
                            kind="source_status",
                            created_at=now_iso,
                        )
                        changes_recorded += 1
                elif req.source_status_rev == existing_status_rev and (
                    bool(req.coverage_gap) != existing_gap
                ):
                    raise TelemetryRevisionConflictError(
                        f"Divergent coverage_gap at source_status_rev={req.source_status_rev} "
                        f"for source_incarnation={req.source_incarnation!r}"
                    )
                # Older source_status_rev (< existing_status_rev) is intentionally ignored.

            # 2. Runs (strict source_rev monotonicity + anti-resurrection + freshness).
            for run in req.runs:
                existing_run = conn.execute(
                    """
                    SELECT source_rev, canonical_hash, last_heartbeat_at
                    FROM remote_runs
                    WHERE workspace_id = ? AND project_id = ?
                      AND source_incarnation = ? AND source_run_id = ?
                    """,
                    (req.workspace_id, req.project_id, req.source_incarnation, run.source_run_id),
                ).fetchone()

                if existing_run is None:
                    tombstone = conn.execute(
                        """
                        SELECT pruned_max_source_rev
                        FROM pruned_run_tombstones
                        WHERE workspace_id = ? AND project_id = ?
                          AND source_incarnation = ? AND source_run_id = ?
                        """,
                        (
                            req.workspace_id,
                            req.project_id,
                            req.source_incarnation,
                            run.source_run_id,
                        ),
                    ).fetchone()
                    below_prune_floor = self._is_below_prune_floor(
                        run, terminal_floor, abandoned_floor
                    )
                    if tombstone is not None:
                        pruned_max_rev = int(tombstone["pruned_max_source_rev"])
                        if run.source_rev <= pruned_max_rev or below_prune_floor:
                            if below_prune_floor and run.source_rev > pruned_max_rev:
                                self._upsert_pruned_tombstone_in_tx(
                                    conn,
                                    workspace_id=req.workspace_id,
                                    project_id=req.project_id,
                                    source_incarnation=req.source_incarnation,
                                    source_run_id=run.source_run_id,
                                    pruned_max_source_rev=run.source_rev,
                                    pruned_at=now_iso,
                                )
                            result.ignored_runs += 1
                            pruned_runs_in_batch.add(run.source_run_id)
                            continue
                        conn.execute(
                            """
                            DELETE FROM pruned_run_tombstones
                            WHERE workspace_id = ? AND project_id = ?
                              AND source_incarnation = ? AND source_run_id = ?
                            """,
                            (
                                req.workspace_id,
                                req.project_id,
                                req.source_incarnation,
                                run.source_run_id,
                            ),
                        )
                    elif below_prune_floor:
                        self._upsert_pruned_tombstone_in_tx(
                            conn,
                            workspace_id=req.workspace_id,
                            project_id=req.project_id,
                            source_incarnation=req.source_incarnation,
                            source_run_id=run.source_run_id,
                            pruned_max_source_rev=run.source_rev,
                            pruned_at=now_iso,
                        )
                        result.ignored_runs += 1
                        pruned_runs_in_batch.add(run.source_run_id)
                        continue

                incoming_hash = canonical_entity_hash(run)

                if existing_run is not None:
                    existing_rev = int(existing_run["source_rev"])
                    if run.source_rev < existing_rev:
                        result.ignored_runs += 1
                        continue
                    if run.source_rev == existing_rev:
                        if str(existing_run["canonical_hash"]) == incoming_hash:
                            result.noop_runs += 1
                            continue
                        raise TelemetryRevisionConflictError(
                            f"Divergent run payload for {run.source_run_id!r} "
                            f"at source_rev={run.source_rev}"
                        )
                    next_heartbeat_at: str | None = (
                        now_iso
                        if self._is_freshly_live_run(run, now_dt, eff_freshness)
                        else existing_run["last_heartbeat_at"]
                    )
                    conn.execute(
                        """
                        UPDATE remote_runs SET
                            source_host = ?,
                            spec_id = ?,
                            spec_sha = ?,
                            phase = ?,
                            stage = ?,
                            branch_name = ?,
                            target_branch = ?,
                            base_sha = ?,
                            head_sha = ?,
                            merge_sha = ?,
                            autofix_round = ?,
                            max_autofix_rounds = ?,
                            pr_number = ?,
                            pr_url = ?,
                            pr_approved = ?,
                            needs_human_gate = ?,
                            had_human_intervention = ?,
                            status_reason = ?,
                            executor_host = ?,
                            ade_provider = ?,
                            ade_workspace_ref = ?,
                            coding_session_ref = ?,
                            lessons_used_json = ?,
                            changed_files_json = ?,
                            coding_ms = ?,
                            review_ms = ?,
                            autofix_ms = ?,
                            verify_ms = ?,
                            parent_source_incarnation = ?,
                            parent_run_id = ?,
                            imported_coding_ms = ?,
                            imported_autofix_ms = ?,
                            started_at = ?,
                            updated_at = ?,
                            finished_at = ?,
                            source_rev = ?,
                            canonical_hash = ?,
                            last_heartbeat_at = ?,
                            ingested_at = ?
                        WHERE workspace_id = ? AND project_id = ?
                          AND source_incarnation = ? AND source_run_id = ?
                        """,
                        (
                            req.source_host,
                            run.spec_id,
                            run.spec_sha,
                            run.phase.value,
                            run.stage.value,
                            run.branch_name,
                            run.target_branch,
                            run.base_sha,
                            run.head_sha,
                            run.merge_sha,
                            run.autofix_round,
                            run.max_autofix_rounds,
                            run.pr_number,
                            run.pr_url,
                            int(run.pr_approved),
                            run.needs_human_gate.value if run.needs_human_gate else None,
                            int(run.had_human_intervention),
                            run.status_reason,
                            run.executor_host,
                            run.ade_provider,
                            run.ade_workspace_ref,
                            run.coding_session_ref,
                            json.dumps(run.lessons_used),
                            json.dumps(run.changed_files),
                            run.coding_ms,
                            run.review_ms,
                            run.autofix_ms,
                            run.verify_ms,
                            run.parent_source_incarnation,
                            run.parent_run_id,
                            run.imported_coding_ms,
                            run.imported_autofix_ms,
                            run.started_at,
                            run.updated_at,
                            run.finished_at,
                            run.source_rev,
                            incoming_hash,
                            next_heartbeat_at,
                            now_iso,
                            req.workspace_id,
                            req.project_id,
                            req.source_incarnation,
                            run.source_run_id,
                        ),
                    )
                else:
                    initial_heartbeat_at: str | None = (
                        now_iso if self._is_freshly_live_run(run, now_dt, eff_freshness) else None
                    )
                    conn.execute(
                        """
                        INSERT INTO remote_runs (
                            workspace_id, project_id, source_incarnation, source_run_id,
                            source_host, spec_id, spec_sha, phase, stage,
                            branch_name, target_branch, base_sha, head_sha, merge_sha,
                            autofix_round, max_autofix_rounds, pr_number, pr_url, pr_approved,
                            needs_human_gate, had_human_intervention, status_reason,
                            executor_host, ade_provider, ade_workspace_ref, coding_session_ref,
                            lessons_used_json, changed_files_json,
                            coding_ms, review_ms, autofix_ms, verify_ms,
                            parent_source_incarnation, parent_run_id,
                            imported_coding_ms, imported_autofix_ms,
                            started_at, updated_at, finished_at,
                            source_rev, canonical_hash, last_heartbeat_at, ingested_at
                        ) VALUES (
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                        )
                        """,
                        (
                            req.workspace_id,
                            req.project_id,
                            req.source_incarnation,
                            run.source_run_id,
                            req.source_host,
                            run.spec_id,
                            run.spec_sha,
                            run.phase.value,
                            run.stage.value,
                            run.branch_name,
                            run.target_branch,
                            run.base_sha,
                            run.head_sha,
                            run.merge_sha,
                            run.autofix_round,
                            run.max_autofix_rounds,
                            run.pr_number,
                            run.pr_url,
                            int(run.pr_approved),
                            run.needs_human_gate.value if run.needs_human_gate else None,
                            int(run.had_human_intervention),
                            run.status_reason,
                            run.executor_host,
                            run.ade_provider,
                            run.ade_workspace_ref,
                            run.coding_session_ref,
                            json.dumps(run.lessons_used),
                            json.dumps(run.changed_files),
                            run.coding_ms,
                            run.review_ms,
                            run.autofix_ms,
                            run.verify_ms,
                            run.parent_source_incarnation,
                            run.parent_run_id,
                            run.imported_coding_ms,
                            run.imported_autofix_ms,
                            run.started_at,
                            run.updated_at,
                            run.finished_at,
                            run.source_rev,
                            incoming_hash,
                            initial_heartbeat_at,
                            now_iso,
                        ),
                    )

                result.accepted_runs += 1
                self._record_hub_change_in_tx(
                    conn,
                    project_id=req.project_id,
                    spec_id=run.spec_id,
                    run_uid=make_run_uid(req.source_incarnation, run.source_run_id),
                    kind=TelemetryEntityKind.RUN.value,
                    created_at=now_iso,
                )
                changes_recorded += 1

            # 3. Timeline steps (parent validation + strict source_rev monotonicity).
            parent_spec_cache: dict[str, str] = {}

            def _resolve_parent_spec_or_pruned(source_run_id: str) -> tuple[str | None, bool]:
                """Return `(spec_id, is_pruned)` or raise `TelemetryOrphanReferenceError`."""
                if source_run_id in parent_spec_cache:
                    return parent_spec_cache[source_run_id], False
                parent_row = conn.execute(
                    """
                    SELECT spec_id FROM remote_runs
                    WHERE workspace_id = ? AND project_id = ?
                      AND source_incarnation = ? AND source_run_id = ?
                    """,
                    (req.workspace_id, req.project_id, req.source_incarnation, source_run_id),
                ).fetchone()
                if parent_row is not None:
                    spec_id_val = str(parent_row["spec_id"])
                    parent_spec_cache[source_run_id] = spec_id_val
                    return spec_id_val, False
                if source_run_id in pruned_runs_in_batch:
                    return None, True
                tombstone_row = conn.execute(
                    """
                    SELECT 1 FROM pruned_run_tombstones
                    WHERE workspace_id = ? AND project_id = ?
                      AND source_incarnation = ? AND source_run_id = ?
                    """,
                    (req.workspace_id, req.project_id, req.source_incarnation, source_run_id),
                ).fetchone()
                if tombstone_row is not None:
                    return None, True
                raise TelemetryOrphanReferenceError(
                    f"Orphan telemetry child references unknown parent run "
                    f"{source_run_id!r} in project {req.project_id!r} "
                    f"(source_incarnation={req.source_incarnation!r})"
                )

            for step in req.steps:
                spec_id_for_step, is_pruned = _resolve_parent_spec_or_pruned(step.source_run_id)
                if is_pruned:
                    result.ignored_steps += 1
                    continue

                incoming_hash = canonical_entity_hash(step)
                existing_step = conn.execute(
                    """
                    SELECT source_rev, canonical_hash
                    FROM remote_timeline_steps
                    WHERE workspace_id = ? AND project_id = ?
                      AND source_incarnation = ? AND source_run_id = ? AND step_id = ?
                    """,
                    (
                        req.workspace_id,
                        req.project_id,
                        req.source_incarnation,
                        step.source_run_id,
                        step.step_id,
                    ),
                ).fetchone()

                if existing_step is not None:
                    existing_rev = int(existing_step["source_rev"])
                    if step.source_rev < existing_rev:
                        result.ignored_steps += 1
                        continue
                    if step.source_rev == existing_rev:
                        if str(existing_step["canonical_hash"]) == incoming_hash:
                            result.noop_steps += 1
                            continue
                        raise TelemetryRevisionConflictError(
                            f"Divergent step payload for {step.step_id!r} "
                            f"on run {step.source_run_id!r} at source_rev={step.source_rev}"
                        )
                    conn.execute(
                        """
                        UPDATE remote_timeline_steps SET
                            seq = ?,
                            round_num = ?,
                            kind = ?,
                            status = ?,
                            detail = ?,
                            output_excerpt = ?,
                            duration_ms = ?,
                            started_at = ?,
                            finished_at = ?,
                            source_rev = ?,
                            canonical_hash = ?,
                            ingested_at = ?
                        WHERE workspace_id = ? AND project_id = ?
                          AND source_incarnation = ? AND source_run_id = ? AND step_id = ?
                        """,
                        (
                            step.seq,
                            step.round_num,
                            step.kind.value,
                            step.status.value,
                            step.detail,
                            step.output_excerpt,
                            step.duration_ms,
                            step.started_at,
                            step.finished_at,
                            step.source_rev,
                            incoming_hash,
                            now_iso,
                            req.workspace_id,
                            req.project_id,
                            req.source_incarnation,
                            step.source_run_id,
                            step.step_id,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO remote_timeline_steps (
                            workspace_id, project_id, source_incarnation, source_run_id, step_id,
                            seq, round_num, kind, status, detail, output_excerpt, duration_ms,
                            started_at, finished_at, source_rev, canonical_hash, ingested_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            req.workspace_id,
                            req.project_id,
                            req.source_incarnation,
                            step.source_run_id,
                            step.step_id,
                            step.seq,
                            step.round_num,
                            step.kind.value,
                            step.status.value,
                            step.detail,
                            step.output_excerpt,
                            step.duration_ms,
                            step.started_at,
                            step.finished_at,
                            step.source_rev,
                            incoming_hash,
                            now_iso,
                        ),
                    )

                result.accepted_steps += 1
                self._record_hub_change_in_tx(
                    conn,
                    project_id=req.project_id,
                    spec_id=spec_id_for_step,
                    run_uid=make_run_uid(req.source_incarnation, step.source_run_id),
                    kind=TelemetryEntityKind.STEP.value,
                    created_at=now_iso,
                )
                changes_recorded += 1

            # 4. Review findings (parent validation + strict source_rev monotonicity).
            for finding in req.findings:
                spec_id_for_finding, is_pruned = _resolve_parent_spec_or_pruned(
                    finding.source_run_id
                )
                if is_pruned:
                    result.ignored_findings += 1
                    continue

                incoming_hash = canonical_entity_hash(finding)
                existing_finding = conn.execute(
                    """
                    SELECT source_rev, canonical_hash
                    FROM remote_review_findings
                    WHERE workspace_id = ? AND project_id = ?
                      AND source_incarnation = ? AND source_run_id = ? AND finding_id = ?
                    """,
                    (
                        req.workspace_id,
                        req.project_id,
                        req.source_incarnation,
                        finding.source_run_id,
                        finding.finding_id,
                    ),
                ).fetchone()

                if existing_finding is not None:
                    existing_rev = int(existing_finding["source_rev"])
                    if finding.source_rev < existing_rev:
                        result.ignored_findings += 1
                        continue
                    if finding.source_rev == existing_rev:
                        if str(existing_finding["canonical_hash"]) == incoming_hash:
                            result.noop_findings += 1
                            continue
                        raise TelemetryRevisionConflictError(
                            f"Divergent finding payload for {finding.finding_id!r} "
                            f"on run {finding.source_run_id!r} at source_rev={finding.source_rev}"
                        )
                    conn.execute(
                        """
                        UPDATE remote_review_findings SET
                            origin_finding_id = ?,
                            round_num = ?,
                            severity = ?,
                            category = ?,
                            title = ?,
                            file_path = ?,
                            line = ?,
                            detail = ?,
                            evidence_trace = ?,
                            spec_clause = ?,
                            disposition = ?,
                            disposition_reason = ?,
                            delta = ?,
                            diff_excerpt = ?,
                            source_rev = ?,
                            canonical_hash = ?,
                            ingested_at = ?
                        WHERE workspace_id = ? AND project_id = ?
                          AND source_incarnation = ? AND source_run_id = ? AND finding_id = ?
                        """,
                        (
                            finding.origin_finding_id,
                            finding.round_num,
                            finding.severity.value,
                            finding.category,
                            finding.title,
                            finding.file_path,
                            finding.line,
                            finding.detail,
                            finding.evidence_trace,
                            finding.spec_clause,
                            finding.disposition.value,
                            finding.disposition_reason,
                            finding.delta.value if finding.delta else None,
                            finding.diff_excerpt,
                            finding.source_rev,
                            incoming_hash,
                            now_iso,
                            req.workspace_id,
                            req.project_id,
                            req.source_incarnation,
                            finding.source_run_id,
                            finding.finding_id,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO remote_review_findings (
                            workspace_id, project_id, source_incarnation, source_run_id,
                            finding_id, origin_finding_id, round_num, severity, category,
                            title, file_path, line, detail, evidence_trace, spec_clause,
                            disposition, disposition_reason, delta, diff_excerpt,
                            source_rev, canonical_hash, ingested_at
                        ) VALUES (
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                        )
                        """,
                        (
                            req.workspace_id,
                            req.project_id,
                            req.source_incarnation,
                            finding.source_run_id,
                            finding.finding_id,
                            finding.origin_finding_id,
                            finding.round_num,
                            finding.severity.value,
                            finding.category,
                            finding.title,
                            finding.file_path,
                            finding.line,
                            finding.detail,
                            finding.evidence_trace,
                            finding.spec_clause,
                            finding.disposition.value,
                            finding.disposition_reason,
                            finding.delta.value if finding.delta else None,
                            finding.diff_excerpt,
                            finding.source_rev,
                            incoming_hash,
                            now_iso,
                        ),
                    )

                result.accepted_findings += 1
                self._record_hub_change_in_tx(
                    conn,
                    project_id=req.project_id,
                    spec_id=spec_id_for_finding,
                    run_uid=make_run_uid(req.source_incarnation, finding.source_run_id),
                    kind=TelemetryEntityKind.FINDING.value,
                    created_at=now_iso,
                )
                changes_recorded += 1

            if changes_recorded > 0:
                self._trim_hub_changes_in_tx(conn)
            result.changes_recorded = changes_recorded

        return result

    def record_heartbeat(
        self,
        req: TelemetryHeartbeatRequest,
        *,
        now_utc: datetime | str | None = None,
    ) -> TelemetryHeartbeatResult:
        """Record an ordered heartbeat and refresh `last_heartbeat_at` ONLY for `active_run_ids`."""
        _now_dt, now_iso = _resolve_now_utc(now_utc)
        with self._write_tx() as conn:
            status_row = conn.execute(
                """
                SELECT last_heartbeat_seq
                FROM source_status
                WHERE workspace_id = ? AND project_id = ? AND source_incarnation = ?
                """,
                (req.workspace_id, req.project_id, req.source_incarnation),
            ).fetchone()

            if status_row is not None and status_row["last_heartbeat_seq"] is not None:
                last_seq = int(status_row["last_heartbeat_seq"])
                if req.heartbeat_seq <= last_seq:
                    return TelemetryHeartbeatResult(
                        applied=False,
                        refreshed_runs=0,
                        heartbeat_seq=last_seq,
                    )

            if status_row is None:
                conn.execute(
                    """
                    INSERT INTO source_status (
                        workspace_id, project_id, source_incarnation, source_host,
                        source_status_rev, coverage_gap, last_heartbeat_seq,
                        last_heartbeat_at, last_ingested_at
                    ) VALUES (?, ?, ?, ?, -1, 0, ?, ?, ?)
                    """,
                    (
                        req.workspace_id,
                        req.project_id,
                        req.source_incarnation,
                        req.source_host,
                        req.heartbeat_seq,
                        now_iso,
                        now_iso,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE source_status
                    SET source_host = ?,
                        last_heartbeat_seq = ?,
                        last_heartbeat_at = ?,
                        last_ingested_at = ?
                    WHERE workspace_id = ? AND project_id = ? AND source_incarnation = ?
                    """,
                    (
                        req.source_host,
                        req.heartbeat_seq,
                        now_iso,
                        now_iso,
                        req.workspace_id,
                        req.project_id,
                        req.source_incarnation,
                    ),
                )

            refreshed_runs = 0
            if req.active_run_ids:
                run_placeholders = ",".join("?" for _ in req.active_run_ids)
                phase_placeholders = ",".join("?" for _ in _TRANSIENT_PHASE_VALUES)
                cursor = conn.execute(
                    f"""
                    UPDATE remote_runs
                    SET last_heartbeat_at = ?
                    WHERE workspace_id = ?
                      AND project_id = ?
                      AND source_incarnation = ?
                      AND source_run_id IN ({run_placeholders})
                      AND phase IN ({phase_placeholders})
                    """,
                    (
                        now_iso,
                        req.workspace_id,
                        req.project_id,
                        req.source_incarnation,
                        *req.active_run_ids,
                        *_TRANSIENT_PHASE_VALUES,
                    ),
                )
                refreshed_runs = int(cursor.rowcount)

            return TelemetryHeartbeatResult(
                applied=True,
                refreshed_runs=refreshed_runs,
                heartbeat_seq=req.heartbeat_seq,
            )

    def prune_before(
        self,
        cutoff_iso: str,
        abandoned_cutoff_iso: str,
        *,
        now_utc: datetime | str | None = None,
    ) -> TelemetryPruneResult:
        """Prune expired terminal runs and abandoned stale transient runs with tombstones."""
        cutoff_dt = parse_iso_utc(cutoff_iso)
        if cutoff_dt is None:
            raise ValueError(f"Invalid cutoff_iso timestamp: {cutoff_iso!r}")
        abandoned_dt = parse_iso_utc(abandoned_cutoff_iso)
        if abandoned_dt is None:
            raise ValueError(f"Invalid abandoned_cutoff_iso timestamp: {abandoned_cutoff_iso!r}")

        norm_cutoff_iso = _format_utc_iso(cutoff_dt)
        norm_abandoned_iso = _format_utc_iso(abandoned_dt)
        _now_dt, now_iso = _resolve_now_utc(now_utc)
        result = TelemetryPruneResult()

        with self._write_tx() as conn:
            # Advance monotonic prune floors so future replays of pruned history are rejected.
            floor_row = conn.execute(
                "SELECT terminal_cutoff_iso, abandoned_cutoff_iso FROM hub_prune_state WHERE id = 1"
            ).fetchone()
            next_terminal_floor = _pick_newer_dt(
                floor_row["terminal_cutoff_iso"] if floor_row else None,
                norm_cutoff_iso,
            )
            next_abandoned_floor = _pick_newer_dt(
                floor_row["abandoned_cutoff_iso"] if floor_row else None,
                norm_abandoned_iso,
            )
            conn.execute(
                """
                INSERT INTO hub_prune_state (
                    id, terminal_cutoff_iso, abandoned_cutoff_iso, updated_at
                ) VALUES (1, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    terminal_cutoff_iso = excluded.terminal_cutoff_iso,
                    abandoned_cutoff_iso = excluded.abandoned_cutoff_iso,
                    updated_at = excluded.updated_at
                """,
                (next_terminal_floor, next_abandoned_floor, now_iso),
            )

            rows = conn.execute(
                """
                SELECT workspace_id, project_id, source_incarnation, source_run_id,
                       spec_id, phase, source_rev, updated_at, finished_at,
                       last_heartbeat_at
                FROM remote_runs
                """
            ).fetchall()

            to_prune: list[tuple[sqlite3.Row, bool]] = []
            for row in rows:
                phase = RunPhase(str(row["phase"]))
                if phase.is_transient:
                    liveness_ts = row["last_heartbeat_at"] or row["updated_at"]
                    liveness_dt = parse_iso_utc(str(liveness_ts)) if liveness_ts else None
                    if liveness_dt is not None and liveness_dt < abandoned_dt:
                        to_prune.append((row, True))
                else:
                    terminal_ts = row["finished_at"] or row["updated_at"]
                    terminal_dt = parse_iso_utc(str(terminal_ts)) if terminal_ts else None
                    if terminal_dt is not None and terminal_dt < cutoff_dt:
                        to_prune.append((row, False))

            affected_projects: set[str] = set()
            for row, is_abandoned in to_prune:
                pk = (
                    str(row["workspace_id"]),
                    str(row["project_id"]),
                    str(row["source_incarnation"]),
                    str(row["source_run_id"]),
                )
                step_count_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM remote_timeline_steps
                    WHERE workspace_id = ? AND project_id = ?
                      AND source_incarnation = ? AND source_run_id = ?
                    """,
                    pk,
                ).fetchone()
                finding_count_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM remote_review_findings
                    WHERE workspace_id = ? AND project_id = ?
                      AND source_incarnation = ? AND source_run_id = ?
                    """,
                    pk,
                ).fetchone()
                result.pruned_steps += int(step_count_row["cnt"]) if step_count_row else 0
                result.pruned_findings += int(finding_count_row["cnt"]) if finding_count_row else 0

                self._upsert_pruned_tombstone_in_tx(
                    conn,
                    workspace_id=pk[0],
                    project_id=pk[1],
                    source_incarnation=pk[2],
                    source_run_id=pk[3],
                    pruned_max_source_rev=int(row["source_rev"]),
                    pruned_at=now_iso,
                )
                result.tombstones_recorded += 1

                conn.execute(
                    """
                    DELETE FROM remote_runs
                    WHERE workspace_id = ? AND project_id = ?
                      AND source_incarnation = ? AND source_run_id = ?
                    """,
                    pk,
                )
                if is_abandoned:
                    result.pruned_abandoned_runs += 1
                else:
                    result.pruned_terminal_runs += 1
                affected_projects.add(str(row["project_id"]))

            if affected_projects:
                for proj_id in sorted(affected_projects):
                    self._record_hub_change_in_tx(
                        conn,
                        project_id=proj_id,
                        spec_id=None,
                        run_uid=None,
                        kind="retention_prune",
                        created_at=now_iso,
                    )
                self._trim_hub_changes_in_tx(conn)

        return result

    # ------------------------------------------------------------------
    # Read-Only Queries
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_remote_run(row: sqlite3.Row) -> RemoteRunRecord:
        gate_raw = row["needs_human_gate"]
        return RemoteRunRecord(
            workspace_id=str(row["workspace_id"]),
            project_id=str(row["project_id"]),
            source_incarnation=str(row["source_incarnation"]),
            source_host=str(row["source_host"]),
            run_uid=make_run_uid(str(row["source_incarnation"]), str(row["source_run_id"])),
            source_run_id=str(row["source_run_id"]),
            spec_id=str(row["spec_id"]),
            spec_sha=row["spec_sha"],
            phase=RunPhase(str(row["phase"])),
            stage=RunStage(str(row["stage"])),
            branch_name=str(row["branch_name"]),
            target_branch=str(row["target_branch"]),
            base_sha=row["base_sha"],
            head_sha=row["head_sha"],
            merge_sha=row["merge_sha"],
            autofix_round=int(row["autofix_round"]),
            max_autofix_rounds=int(row["max_autofix_rounds"]),
            pr_number=row["pr_number"],
            pr_url=row["pr_url"],
            pr_approved=bool(row["pr_approved"]),
            needs_human_gate=NeedsHumanGate(str(gate_raw)) if gate_raw else None,
            had_human_intervention=bool(row["had_human_intervention"]),
            status_reason=str(row["status_reason"]),
            executor_host=row["executor_host"],
            ade_provider=row["ade_provider"],
            ade_workspace_ref=row["ade_workspace_ref"],
            coding_session_ref=row["coding_session_ref"],
            lessons_used=json.loads(str(row["lessons_used_json"])),
            changed_files=json.loads(str(row["changed_files_json"])),
            coding_ms=int(row["coding_ms"]),
            review_ms=int(row["review_ms"]),
            autofix_ms=int(row["autofix_ms"]),
            verify_ms=int(row["verify_ms"]),
            parent_source_incarnation=row["parent_source_incarnation"],
            parent_run_id=row["parent_run_id"],
            imported_coding_ms=int(row["imported_coding_ms"]),
            imported_autofix_ms=int(row["imported_autofix_ms"]),
            started_at=str(row["started_at"]),
            updated_at=str(row["updated_at"]),
            finished_at=row["finished_at"],
            source_rev=int(row["source_rev"]),
            last_heartbeat_at=row["last_heartbeat_at"],
            ingested_at=str(row["ingested_at"]),
        )

    @staticmethod
    def _row_to_remote_step(row: sqlite3.Row) -> RemoteStepRecord:
        return RemoteStepRecord(
            workspace_id=str(row["workspace_id"]),
            project_id=str(row["project_id"]),
            source_incarnation=str(row["source_incarnation"]),
            run_uid=make_run_uid(str(row["source_incarnation"]), str(row["source_run_id"])),
            source_run_id=str(row["source_run_id"]),
            step_id=str(row["step_id"]),
            seq=int(row["seq"]),
            round_num=int(row["round_num"]),
            kind=StepKind(str(row["kind"])),
            status=StepStatus(str(row["status"])),
            detail=str(row["detail"]),
            output_excerpt=str(row["output_excerpt"]),
            duration_ms=int(row["duration_ms"]),
            started_at=str(row["started_at"]),
            finished_at=row["finished_at"],
            source_rev=int(row["source_rev"]),
            ingested_at=str(row["ingested_at"]),
        )

    @staticmethod
    def _row_to_remote_finding(row: sqlite3.Row) -> RemoteFindingRecord:
        delta_raw = row["delta"]
        return RemoteFindingRecord(
            workspace_id=str(row["workspace_id"]),
            project_id=str(row["project_id"]),
            source_incarnation=str(row["source_incarnation"]),
            run_uid=make_run_uid(str(row["source_incarnation"]), str(row["source_run_id"])),
            source_run_id=str(row["source_run_id"]),
            finding_id=str(row["finding_id"]),
            origin_finding_id=row["origin_finding_id"],
            round_num=int(row["round_num"]),
            severity=FindingSeverity(str(row["severity"])),
            category=str(row["category"]),
            title=str(row["title"]),
            file_path=row["file_path"],
            line=row["line"],
            detail=str(row["detail"]),
            evidence_trace=str(row["evidence_trace"]),
            spec_clause=row["spec_clause"],
            disposition=FindingDisposition(str(row["disposition"])),
            disposition_reason=str(row["disposition_reason"]),
            delta=FindingDelta(str(delta_raw)) if delta_raw else None,
            diff_excerpt=str(row["diff_excerpt"]),
            source_rev=int(row["source_rev"]),
            ingested_at=str(row["ingested_at"]),
        )

    def _can_read(self) -> bool:
        return self._conn is not None and self._schema_ready

    def list_runs(
        self,
        *,
        workspace_id: str | None = None,
        project_id: str | None = None,
        spec_id: str | None = None,
        source_incarnation: str | None = None,
        phases: list[RunPhase] | None = None,
        limit: int | None = None,
    ) -> list[RemoteRunRecord]:
        """List replicated runs newest-first with optional filters."""
        if limit is not None and limit <= 0:
            return []
        with self._lock:
            if not self._can_read():
                return []
            conn = self._require_conn()
            clauses: list[str] = []
            params: list[Any] = []
            if workspace_id is not None:
                clauses.append("workspace_id = ?")
                params.append(workspace_id)
            if project_id is not None:
                clauses.append("project_id = ?")
                params.append(project_id)
            if spec_id is not None:
                clauses.append("spec_id = ?")
                params.append(spec_id.strip().upper())
            if source_incarnation is not None:
                clauses.append("source_incarnation = ?")
                params.append(source_incarnation)
            if phases:
                placeholders = ",".join("?" for _ in phases)
                clauses.append(f"phase IN ({placeholders})")
                params.extend(phase.value for phase in phases)

            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            limit_clause = ""
            if limit is not None:
                limit_clause = " LIMIT ?"
                params.append(int(limit))
            rows = conn.execute(
                f"SELECT * FROM remote_runs {where} "
                f"ORDER BY started_at DESC, updated_at DESC, source_run_id DESC{limit_clause}",
                params,
            ).fetchall()
            return [self._row_to_remote_run(row) for row in rows]

    def get_run(
        self,
        *,
        workspace_id: str,
        project_id: str,
        source_incarnation: str,
        source_run_id: str,
    ) -> RemoteRunRecord | None:
        """Fetch a single replicated run by its composite primary key."""
        with self._lock:
            if not self._can_read():
                return None
            conn = self._require_conn()
            row = conn.execute(
                """
                SELECT * FROM remote_runs
                WHERE workspace_id = ? AND project_id = ?
                  AND source_incarnation = ? AND source_run_id = ?
                """,
                (workspace_id, project_id, source_incarnation, source_run_id),
            ).fetchone()
            return self._row_to_remote_run(row) if row else None

    def list_steps(
        self,
        *,
        workspace_id: str,
        project_id: str,
        source_incarnation: str,
        source_run_id: str,
    ) -> list[RemoteStepRecord]:
        """Return ordered timeline steps (`seq ASC`) for a single replicated run."""
        with self._lock:
            if not self._can_read():
                return []
            conn = self._require_conn()
            rows = conn.execute(
                """
                SELECT * FROM remote_timeline_steps
                WHERE workspace_id = ? AND project_id = ?
                  AND source_incarnation = ? AND source_run_id = ?
                ORDER BY seq ASC, step_id ASC
                """,
                (workspace_id, project_id, source_incarnation, source_run_id),
            ).fetchall()
            return [self._row_to_remote_step(row) for row in rows]

    def list_findings(
        self,
        *,
        workspace_id: str,
        project_id: str,
        source_incarnation: str,
        source_run_id: str,
        round_num: int | None = None,
    ) -> list[RemoteFindingRecord]:
        """Return review findings ordered by `(round_num ASC, finding_id ASC)`."""
        with self._lock:
            if not self._can_read():
                return []
            conn = self._require_conn()
            if round_num is None:
                rows = conn.execute(
                    """
                    SELECT * FROM remote_review_findings
                    WHERE workspace_id = ? AND project_id = ?
                      AND source_incarnation = ? AND source_run_id = ?
                    ORDER BY round_num ASC, finding_id ASC
                    """,
                    (workspace_id, project_id, source_incarnation, source_run_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM remote_review_findings
                    WHERE workspace_id = ? AND project_id = ?
                      AND source_incarnation = ? AND source_run_id = ?
                      AND round_num = ?
                    ORDER BY round_num ASC, finding_id ASC
                    """,
                    (workspace_id, project_id, source_incarnation, source_run_id, round_num),
                ).fetchall()
            return [self._row_to_remote_finding(row) for row in rows]

    def list_changes_since(
        self,
        since_seq: int = 0,
        *,
        project_id: str | None = None,
        limit: int | None = None,
    ) -> list[HubChangeRecord]:
        """Return bounded `hub_changes` entries with `seq > since_seq` ordered by `seq ASC`."""
        if limit is not None and limit <= 0:
            return []
        with self._lock:
            if not self._can_read():
                return []
            conn = self._require_conn()
            clauses = ["seq > ?"]
            params: list[Any] = [int(since_seq)]
            if project_id is not None:
                clauses.append("project_id = ?")
                params.append(project_id)
            where = f"WHERE {' AND '.join(clauses)}"
            limit_clause = ""
            if limit is not None:
                limit_clause = " LIMIT ?"
                params.append(int(limit))
            rows = conn.execute(
                f"SELECT * FROM hub_changes {where} ORDER BY seq ASC{limit_clause}",
                params,
            ).fetchall()
            return [
                HubChangeRecord(
                    seq=int(row["seq"]),
                    project_id=str(row["project_id"]),
                    spec_id=row["spec_id"],
                    run_uid=row["run_uid"],
                    kind=str(row["kind"]),
                    created_at=str(row["created_at"]),
                )
                for row in rows
            ]

    def list_source_statuses(
        self,
        *,
        workspace_id: str | None = None,
        project_id: str | None = None,
    ) -> list[SourceStatusRecord]:
        """List monotonic source liveness and coverage status records."""
        with self._lock:
            if not self._can_read():
                return []
            conn = self._require_conn()
            clauses: list[str] = []
            params: list[Any] = []
            if workspace_id is not None:
                clauses.append("workspace_id = ?")
                params.append(workspace_id)
            if project_id is not None:
                clauses.append("project_id = ?")
                params.append(project_id)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(
                f"SELECT * FROM source_status {where} "
                "ORDER BY workspace_id ASC, project_id ASC, source_incarnation ASC",
                params,
            ).fetchall()
            return [
                SourceStatusRecord(
                    workspace_id=str(row["workspace_id"]),
                    project_id=str(row["project_id"]),
                    source_incarnation=str(row["source_incarnation"]),
                    source_host=str(row["source_host"]),
                    source_status_rev=int(row["source_status_rev"]),
                    coverage_gap=bool(row["coverage_gap"]),
                    last_heartbeat_seq=row["last_heartbeat_seq"],
                    last_heartbeat_at=row["last_heartbeat_at"],
                    last_ingested_at=str(row["last_ingested_at"]),
                )
                for row in rows
            ]

    def sources_seen_count(
        self,
        *,
        workspace_id: str | None = None,
        project_id: str | None = None,
    ) -> int:
        """Return total number of distinct source incarnations recorded in `source_status`."""
        with self._lock:
            if not self._can_read():
                return 0
            conn = self._require_conn()
            clauses: list[str] = []
            params: list[Any] = []
            if workspace_id is not None:
                clauses.append("workspace_id = ?")
                params.append(workspace_id)
            if project_id is not None:
                clauses.append("project_id = ?")
                params.append(project_id)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            row = conn.execute(
                f"SELECT COUNT(DISTINCT source_incarnation) AS cnt FROM source_status {where}",
                params,
            ).fetchone()
            return int(row["cnt"]) if row else 0


def open_telemetry_hub_store(
    workspace_root: Path,
    *,
    read_only: bool = False,
    freshness_window_sec: int = DEFAULT_FRESHNESS_WINDOW_SEC,
) -> SQLiteTelemetryHubStore:
    """Open the isolated telemetry hub SQLite store rooted under `workspace_root`."""
    return SQLiteTelemetryHubStore(
        telemetry_hub_db_path(workspace_root),
        read_only=read_only,
        freshness_window_sec=freshness_window_sec,
    )
