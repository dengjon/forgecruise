"""Single-writer SQLite (WAL) runtime store, event ledger, and async SSE pub/sub broker."""

from __future__ import annotations

import asyncio
import json
import os
import random
import sqlite3
import stat
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from forgecruise.models import (
    BaseSyncStrategy,
    BoundaryApprovalGrant,
    CheckStatus,
    ControlIntent,
    ControlIntentKind,
    ControlIntentStatus,
    DispatchMode,
    FinalAuditStatus,
    FindingDelta,
    FindingDisposition,
    FindingSeverity,
    MergeStrategy,
    NeedsHumanGate,
    PathBoundaryCheck,
    ReasoningEffort,
    ReviewFinding,
    RunDetail,
    RunPhase,
    RunRecord,
    RunReviewAuditState,
    RunStage,
    RuntimeEvent,
    SpecContract,
    SpecControls,
    SpecKind,
    SpecStatus,
    StepKind,
    StepOutcomeCode,
    StepStatus,
    TimelineStep,
    utc_now_iso,
)
from forgecruise.projections import (
    bound_redacted_research_text,
    parse_iso_utc,
    redact_payload,
    redact_research_text,
    redact_text,
)
from forgecruise.research.models import (
    DIGEST_RE,
    GIT_OID_RE,
    KEY_RE,
    TERMINAL_RESEARCH_SUBSTATES,
    ExperimentTrial,
    ResearchBudget,
    ResearchContract,
    ResearchSeedBinding,
)


class ResearchBudgetCapacityError(ValueError):
    """Raised when an atomic SQLite budget reservation exceeds aggregate policy ceilings."""


LATEST_SCHEMA_VERSION = 9
DEFAULT_RUN_LEASE_TTL_SEC = 600
SSE_QUEUE_MAXSIZE = 256
BULK_QUERY_CHUNK_SIZE = 400

_ALLOWED_INTROSPECT_TABLES: frozenset[str] = frozenset(
    {"timeline_steps", "review_findings", "runs", "specs_index"}
)
_PROJECTED_STEP_COLUMNS: tuple[str, ...] = (
    "id",
    "run_id",
    "seq",
    "round_num",
    "kind",
    "status",
    "summary",
    "duration_ms",
    "lessons_injected_json",
    "started_at",
    "finished_at",
    "outcome_code",
    "continuation_index",
    "local_exit_code",
    "remote_checks_status",
    "duration_measured",
)
_PROJECTED_STEP_EXCERPT_COLUMNS: tuple[str, ...] = (
    "output_excerpt",
    "diff_excerpt",
)
_PROJECTED_FINDING_COLUMNS: tuple[str, ...] = (
    "id",
    "run_id",
    "round_num",
    "severity",
    "category",
    "file_path",
    "line",
    "title",
    "spec_clause",
    "origin_finding_id",
    "original_severity",
    "disposition",
    "delta",
    "previous_severity",
)
_PROJECTED_FINDING_DETAIL_COLUMNS: tuple[str, ...] = (
    "detail",
    "evidence_trace",
    "disposition_reason",
)


class FinalAuditClaimOutcome(StrEnum):
    """Atomic result of attempting to claim a run's one-time `FINAL_BLOCKER_AUDIT`."""

    CLAIMED = "claimed"
    ALREADY_COMPLETED_CURRENT = "already_completed_current"
    ALREADY_COMPLETED_STALE = "already_completed_stale"
    AMBIGUOUS_RUNNING = "ambiguous_running"
    PRIOR_INCOMPLETE = "prior_incomplete"


@dataclass(frozen=True)
class FinalAuditClaimResult:
    """Outcome, fencing revision, and durable audit state from `claim_final_audit()`."""

    outcome: FinalAuditClaimOutcome
    revision: int
    state: RunReviewAuditState

    @property
    def claimed(self) -> bool:
        """Return True iff this caller atomically acquired the `RUNNING` audit claim."""
        return self.outcome == FinalAuditClaimOutcome.CLAIMED


@dataclass(frozen=True)
class ResearchAttemptRecord:
    """Durable research attempt row persisted in SQLite `research_attempts` (`v9`)."""

    attempt_id: str
    project_id: str
    spec_id: str
    run_id: str
    epoch: int
    spec_sha: str
    base_oid: str
    policy_sha: str
    request_sha: str | None
    backend: str
    job_handle: str | None
    substate: str
    lease_until: str | None
    last_seq: int
    deadline_at: str | None
    bundle_sha: str | None
    audit_sha: str | None
    auditor_report_sha: str | None
    skeptic_report_sha: str | None
    verdict_json: str | None
    active_revision: int
    created_at: str
    updated_at: str
    lease_generation: int = 0

    @property
    def lookup_uncertain(self) -> bool:
        if self.audit_sha or not self.verdict_json:
            return False
        try:
            meta = json.loads(self.verdict_json)
        except ValueError:
            return False
        return isinstance(meta, dict) and meta.get("outcome") == "lookup_uncertain"


def _escape_like_prefix(prefix: str) -> str:
    """Escape SQL LIKE wildcards (`\\`, `%`, `_`) using `\\` as the ESCAPE character."""
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _bound_redacted_excerpt(raw: str, max_chars: int) -> str:
    """Redact secrets before bounding an excerpt to `max_chars` characters."""
    if max_chars <= 0:
        return ""
    cleaned = redact_text(raw).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 3:
        return cleaned[:max_chars]
    return f"{cleaned[: max_chars - 3].rstrip()}..."


def _dedupe_non_empty(values: Sequence[str]) -> list[str]:
    """Return non-empty stripped strings deduplicated in insertion order."""
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in values:
        cleaned = raw.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    return ordered


def _enqueue_bounded(queue: asyncio.Queue[RuntimeEvent], event: RuntimeEvent) -> None:
    """Enqueue an SSE event without blocking or leaking memory when a client lags."""
    if queue.full():
        with suppress(asyncio.QueueEmpty):
            queue.get_nowait()
    with suppress(asyncio.QueueFull):
        queue.put_nowait(event)


_V1_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS specs_index (
        id TEXT PRIMARY KEY,
        slug TEXT NOT NULL,
        title TEXT NOT NULL,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        target_branch TEXT NOT NULL,
        base_branch TEXT,
        promote_from TEXT,
        wait_for_branch_specs INTEGER NOT NULL DEFAULT 1,
        merge_strategy TEXT,
        integration_review INTEGER NOT NULL DEFAULT 1,
        base_sync_strategy TEXT NOT NULL DEFAULT 'trial_merge',
        spec_review INTEGER NOT NULL,
        spec_approved INTEGER NOT NULL,
        depends_on_json TEXT NOT NULL,
        allowed_paths_json TEXT NOT NULL,
        authorized_protected_paths_json TEXT NOT NULL,
        verify_cmd TEXT,
        fast_verify_cmd TEXT,
        owner TEXT,
        reviewers_json TEXT NOT NULL DEFAULT '[]',
        dispatch_mode TEXT NOT NULL DEFAULT 'any',
        coding_timeout_sec INTEGER,
        review_timeout_sec INTEGER,
        max_coding_continuations INTEGER,
        coding_model TEXT,
        coding_effort TEXT,
        review_model TEXT,
        review_effort TEXT,
        file_path TEXT NOT NULL,
        archived INTEGER NOT NULL DEFAULT 0,
        body_markdown TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS runs (
        id TEXT PRIMARY KEY,
        spec_id TEXT NOT NULL,
        phase TEXT NOT NULL,
        stage TEXT NOT NULL DEFAULT 'full',
        branch_name TEXT NOT NULL,
        target_branch TEXT NOT NULL,
        worktree_path TEXT,
        base_sha TEXT,
        head_sha TEXT,
        autofix_round INTEGER NOT NULL DEFAULT 0,
        max_autofix_rounds INTEGER NOT NULL DEFAULT 2,
        pr_number INTEGER,
        pr_url TEXT,
        pr_approved INTEGER NOT NULL DEFAULT 0,
        merge_sha TEXT,
        needs_human_gate TEXT,
        status_reason TEXT NOT NULL DEFAULT '',
        suggested_cli TEXT,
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
        had_human_intervention INTEGER NOT NULL DEFAULT 0,
        boundary_check_json TEXT,
        boundary_approval_json TEXT,
        pause_revision INTEGER NOT NULL DEFAULT 0,
        lease_expires_at TEXT,
        lease_owner_pid INTEGER,
        started_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        finished_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_runs_spec_id ON runs(spec_id, started_at)",
    "CREATE INDEX IF NOT EXISTS idx_runs_phase ON runs(phase)",
    """
    CREATE TABLE IF NOT EXISTS timeline_steps (
        id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
        seq INTEGER NOT NULL,
        round_num INTEGER NOT NULL,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        summary TEXT NOT NULL,
        duration_ms INTEGER NOT NULL DEFAULT 0,
        output_excerpt TEXT NOT NULL DEFAULT '',
        diff_excerpt TEXT NOT NULL DEFAULT '',
        lessons_injected_json TEXT NOT NULL DEFAULT '[]',
        started_at TEXT NOT NULL,
        finished_at TEXT,
        outcome_code TEXT,
        continuation_index INTEGER,
        local_exit_code INTEGER,
        remote_checks_status TEXT,
        duration_measured INTEGER DEFAULT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_steps_run_seq ON timeline_steps(run_id, seq)",
    """
    CREATE TABLE IF NOT EXISTS review_findings (
        id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
        round_num INTEGER NOT NULL,
        severity TEXT NOT NULL,
        category TEXT NOT NULL,
        file_path TEXT,
        line INTEGER,
        title TEXT NOT NULL,
        detail TEXT NOT NULL,
        evidence_trace TEXT NOT NULL DEFAULT '',
        spec_clause TEXT,
        origin_finding_id TEXT,
        original_severity TEXT,
        disposition TEXT NOT NULL DEFAULT 'active',
        disposition_reason TEXT NOT NULL DEFAULT '',
        delta TEXT,
        previous_severity TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_findings_run_round ON review_findings(run_id, round_num)",
    """
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_type TEXT NOT NULL,
        spec_id TEXT,
        run_id TEXT,
        message TEXT NOT NULL,
        payload_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    )
    """,
)

_V1_LEGACY_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "specs_index": (
        ("owner", "TEXT"),
        ("reviewers_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("dispatch_mode", "TEXT NOT NULL DEFAULT 'any'"),
        ("base_branch", "TEXT"),
        ("promote_from", "TEXT"),
        ("wait_for_branch_specs", "INTEGER NOT NULL DEFAULT 1"),
        ("merge_strategy", "TEXT"),
        ("integration_review", "INTEGER NOT NULL DEFAULT 1"),
        ("base_sync_strategy", "TEXT NOT NULL DEFAULT 'trial_merge'"),
        ("coding_timeout_sec", "INTEGER"),
        ("review_timeout_sec", "INTEGER"),
        ("max_coding_continuations", "INTEGER"),
    ),
    "review_findings": (
        ("evidence_trace", "TEXT NOT NULL DEFAULT ''"),
        ("spec_clause", "TEXT"),
        ("origin_finding_id", "TEXT"),
        ("original_severity", "TEXT"),
        ("disposition", "TEXT NOT NULL DEFAULT 'active'"),
        ("disposition_reason", "TEXT NOT NULL DEFAULT ''"),
    ),
    "runs": (
        ("stage", "TEXT NOT NULL DEFAULT 'full'"),
        ("executor_host", "TEXT"),
        ("ade_provider", "TEXT"),
        ("ade_workspace_ref", "TEXT"),
        ("coding_session_ref", "TEXT"),
    ),
}

_V2_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "specs_index": (
        ("coding_model", "TEXT"),
        ("coding_effort", "TEXT"),
        ("review_model", "TEXT"),
        ("review_effort", "TEXT"),
    ),
    "runs": (
        ("had_human_intervention", "INTEGER NOT NULL DEFAULT 0"),
        ("lease_expires_at", "TEXT"),
        ("lease_owner_pid", "INTEGER"),
    ),
    "review_findings": (
        ("delta", "TEXT"),
        ("previous_severity", "TEXT"),
    ),
}

_V5_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "runs": (
        ("boundary_check_json", "TEXT"),
        ("boundary_approval_json", "TEXT"),
        ("pause_revision", "INTEGER NOT NULL DEFAULT 0"),
    ),
}

_V6_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "specs_index": (("fast_verify_cmd", "TEXT"),),
}

_V7_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "specs_index": (("fast_verify_cmd", "TEXT"),),
    "timeline_steps": (
        ("outcome_code", "TEXT"),
        ("continuation_index", "INTEGER"),
        ("local_exit_code", "INTEGER"),
        ("remote_checks_status", "TEXT"),
        ("duration_measured", "INTEGER DEFAULT NULL"),
    ),
}

_V8_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "control_intents": (
        ("request_id", "TEXT"),
        ("actor", "TEXT"),
    ),
    "spec_controls": (
        ("spec_id", "TEXT PRIMARY KEY"),
        ("held", "INTEGER NOT NULL DEFAULT 0"),
        ("hold_reason", "TEXT"),
        ("held_by", "TEXT"),
        ("forced_verify_profile", "TEXT"),
        ("updated_at", "TEXT NOT NULL"),
    ),
}

_V8_INDEX_NAME = "idx_control_intents_request_id"

_V9_SPECS_INDEX_COLUMNS: tuple[tuple[str, str], ...] = (
    ("research_json", "TEXT"),
    ("provenance_from", "TEXT"),
    ("seed_binding_json", "TEXT"),
)

_V9_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "specs_index": _V9_SPECS_INDEX_COLUMNS,
    "research_attempts": (
        ("attempt_id", "TEXT PRIMARY KEY"),
        ("project_id", "TEXT NOT NULL"),
        ("spec_id", "TEXT NOT NULL"),
        ("run_id", "TEXT NOT NULL"),
        ("epoch", "INTEGER NOT NULL"),
        ("spec_sha", "TEXT NOT NULL"),
        ("base_oid", "TEXT NOT NULL"),
        ("policy_sha", "TEXT NOT NULL"),
        ("request_sha", "TEXT"),
        ("backend", "TEXT NOT NULL"),
        ("job_handle", "TEXT"),
        ("substate", "TEXT NOT NULL DEFAULT 'staging'"),
        ("lease_until", "TEXT"),
        ("last_seq", "INTEGER NOT NULL DEFAULT 0"),
        ("deadline_at", "TEXT"),
        ("bundle_sha", "TEXT"),
        ("audit_sha", "TEXT"),
        ("auditor_report_sha", "TEXT"),
        ("skeptic_report_sha", "TEXT"),
        ("verdict_json", "TEXT"),
        ("active_revision", "INTEGER NOT NULL DEFAULT 0"),
        ("created_at", "TEXT NOT NULL"),
        ("updated_at", "TEXT NOT NULL"),
    ),
    "research_trials": (
        ("attempt_id", "TEXT NOT NULL"),
        ("trial_id", "TEXT NOT NULL"),
        ("parent_trial_id", "TEXT"),
        ("seq", "INTEGER NOT NULL"),
        ("seq_hash", "TEXT NOT NULL"),
        ("candidate_sha", "TEXT"),
        ("seed", "INTEGER"),
        ("claimed_score", "REAL"),
        ("state", "TEXT NOT NULL"),
        ("evidence_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("recorded_at", "TEXT NOT NULL"),
    ),
    "research_budget_ledger": (
        ("allocation_id", "TEXT NOT NULL"),
        ("settlement_id", "TEXT NOT NULL"),
        ("attempt_id", "TEXT NOT NULL"),
        ("phase", "TEXT NOT NULL"),
        ("entry_kind", "TEXT NOT NULL"),
        ("wall_seconds", "INTEGER NOT NULL DEFAULT 0"),
        ("cpu_seconds", "INTEGER NOT NULL DEFAULT 0"),
        ("gpu_seconds", "INTEGER NOT NULL DEFAULT 0"),
        ("tokens", "INTEGER NOT NULL DEFAULT 0"),
        ("trials", "INTEGER NOT NULL DEFAULT 0"),
        ("parallelism", "INTEGER NOT NULL DEFAULT 0"),
        ("output_bytes", "INTEGER NOT NULL DEFAULT 0"),
        ("recorded_at", "TEXT NOT NULL"),
    ),
    "research_decisions": (
        ("attempt_id", "TEXT NOT NULL"),
        ("revision", "INTEGER NOT NULL"),
        ("decision_sha", "TEXT NOT NULL UNIQUE"),
        ("action", "TEXT NOT NULL"),
        ("target_kind", "TEXT"),
        ("actor", "TEXT"),
        ("reason", "TEXT NOT NULL DEFAULT ''"),
        ("verdict_json", "TEXT NOT NULL"),
        ("rendered_digests_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("status", "TEXT NOT NULL DEFAULT 'pending'"),
        ("created_at", "TEXT NOT NULL"),
        ("applied_at", "TEXT"),
    ),
    "research_outbox": (
        ("decision_sha", "TEXT NOT NULL"),
        ("effect_key", "TEXT NOT NULL"),
        ("effect_kind", "TEXT NOT NULL"),
        ("spec_id", "TEXT NOT NULL"),
        ("canonical_target", "TEXT"),
        ("reserved_spec_id", "TEXT"),
        ("expected_digest", "TEXT"),
        ("status", "TEXT NOT NULL DEFAULT 'pending'"),
        ("payload_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("created_at", "TEXT NOT NULL"),
        ("applied_at", "TEXT"),
    ),
}

_V9_INDEX_NAMES: tuple[str, ...] = (
    "idx_research_attempts_live_spec",
    "idx_research_attempts_spec_run",
    "idx_research_trials_attempt_seq",
    "idx_research_budget_ledger_attempt",
    "idx_research_outbox_canonical_target",
    "idx_research_outbox_reserved_spec_id",
)

_TERMINAL_RESEARCH_SUBSTATES_SQL = ", ".join(
    f"'{substate}'" for substate in sorted(TERMINAL_RESEARCH_SUBSTATES)
)

_V9_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS research_attempts (
        attempt_id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        spec_id TEXT NOT NULL,
        run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
        epoch INTEGER NOT NULL,
        spec_sha TEXT NOT NULL,
        base_oid TEXT NOT NULL,
        policy_sha TEXT NOT NULL,
        request_sha TEXT,
        backend TEXT NOT NULL,
        job_handle TEXT,
        substate TEXT NOT NULL DEFAULT 'staging',
        lease_until TEXT,
        lease_generation INTEGER NOT NULL DEFAULT 0,
        last_seq INTEGER NOT NULL DEFAULT 0,
        deadline_at TEXT,
        bundle_sha TEXT,
        audit_sha TEXT,
        auditor_report_sha TEXT,
        skeptic_report_sha TEXT,
        verdict_json TEXT,
        active_revision INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    f"""
    CREATE UNIQUE INDEX IF NOT EXISTS idx_research_attempts_live_spec
    ON research_attempts (project_id, spec_id)
    WHERE substate NOT IN ({_TERMINAL_RESEARCH_SUBSTATES_SQL})
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_research_attempts_spec_run
    ON research_attempts (project_id, spec_id, run_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS research_trials (
        attempt_id TEXT NOT NULL REFERENCES research_attempts(attempt_id) ON DELETE CASCADE,
        trial_id TEXT NOT NULL,
        parent_trial_id TEXT,
        seq INTEGER NOT NULL,
        seq_hash TEXT NOT NULL,
        candidate_sha TEXT,
        seed INTEGER,
        claimed_score REAL,
        state TEXT NOT NULL,
        evidence_json TEXT NOT NULL DEFAULT '[]',
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (attempt_id, trial_id)
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_research_trials_attempt_seq
    ON research_trials (attempt_id, seq)
    """,
    """
    CREATE TABLE IF NOT EXISTS research_budget_ledger (
        allocation_id TEXT NOT NULL,
        settlement_id TEXT NOT NULL,
        attempt_id TEXT NOT NULL REFERENCES research_attempts(attempt_id) ON DELETE CASCADE,
        phase TEXT NOT NULL,
        entry_kind TEXT NOT NULL,
        wall_seconds INTEGER NOT NULL DEFAULT 0,
        cpu_seconds INTEGER NOT NULL DEFAULT 0,
        gpu_seconds INTEGER NOT NULL DEFAULT 0,
        tokens INTEGER NOT NULL DEFAULT 0,
        trials INTEGER NOT NULL DEFAULT 0,
        parallelism INTEGER NOT NULL DEFAULT 0,
        output_bytes INTEGER NOT NULL DEFAULT 0,
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (allocation_id, settlement_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_research_budget_ledger_attempt
    ON research_budget_ledger (attempt_id, recorded_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS research_decisions (
        attempt_id TEXT NOT NULL REFERENCES research_attempts(attempt_id) ON DELETE CASCADE,
        revision INTEGER NOT NULL,
        decision_sha TEXT NOT NULL UNIQUE,
        action TEXT NOT NULL,
        target_kind TEXT,
        actor TEXT,
        reason TEXT NOT NULL DEFAULT '',
        verdict_json TEXT NOT NULL,
        rendered_digests_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'pending',
        created_at TEXT NOT NULL,
        applied_at TEXT,
        PRIMARY KEY (attempt_id, revision)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS research_outbox (
        decision_sha TEXT NOT NULL REFERENCES research_decisions(decision_sha) ON DELETE CASCADE,
        effect_key TEXT NOT NULL,
        effect_kind TEXT NOT NULL,
        spec_id TEXT NOT NULL,
        canonical_target TEXT,
        reserved_spec_id TEXT,
        expected_digest TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        payload_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        applied_at TEXT,
        PRIMARY KEY (decision_sha, effect_key)
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_research_outbox_canonical_target
    ON research_outbox (canonical_target)
    WHERE canonical_target IS NOT NULL AND status IN ('pending', 'applied')
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_research_outbox_reserved_spec_id
    ON research_outbox (reserved_spec_id)
    WHERE reserved_spec_id IS NOT NULL AND status IN ('pending', 'applied')
    """,
)


def enable_sqlite_wal_mode(conn: sqlite3.Connection, *, timeout_sec: float = 5.0) -> None:
    """Switch a read-write SQLite connection to WAL mode with jittered retry on `SQLITE_BUSY`.

    Concurrent connections opening a fresh rollback-journal database can deadlock when upgrading
    SHARED -> EXCLUSIVE during `PRAGMA journal_mode=WAL;`, causing SQLite to raise `SQLITE_BUSY`
    immediately despite `PRAGMA busy_timeout`. Checking the current mode first avoids write locks
    on already-WAL databases and retrying with brief jitter resolves startup races cleanly.
    """
    deadline = time.monotonic() + timeout_sec
    attempt = 0
    while True:
        try:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            if row is not None and str(row[0]).strip().lower() == "wal":
                return
            conn.execute("PRAGMA journal_mode=WAL;").fetchone()
            return
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "locked" not in msg and "busy" not in msg:
                raise
            if time.monotonic() >= deadline:
                raise
            attempt += 1
            backoff = min(0.005 * (1.5 ** min(attempt, 10)), 0.1)
            time.sleep(backoff + random.uniform(0.0, 0.015))


class RuntimeStore:
    """Thread-safe transactional SQLite WAL runtime store with async SSE event broker."""

    def __init__(self, db_path: Path, *, read_only: bool = False) -> None:
        self.db_path = db_path
        self.read_only = read_only
        self._lock = threading.RLock()
        self._tx_depth = 0
        self._table_columns_cache: dict[str, frozenset[str]] = {}
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[RuntimeEvent]]] = (
            set()
        )
        if read_only:
            uri = f"{self.db_path.expanduser().resolve().as_uri()}?mode=ro"
            self._conn = sqlite3.connect(
                uri,
                uri=True,
                check_same_thread=False,
                isolation_level=None,
            )
            try:
                self._conn.row_factory = sqlite3.Row
                self._configure_read_only_connection()
            except BaseException:
                self._conn.close()
                raise
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(
                str(self.db_path),
                check_same_thread=False,
                isolation_level=None,
            )
            try:
                self._conn.row_factory = sqlite3.Row
                self._configure_connection()
                self._migrate_schema()
                # Older v9 databases predate the local worker fence. Keep read-only
                # access compatible and avoid taking a writer lock on subsequent opens.
                if not any(
                    row["name"] == "lease_generation"
                    for row in self._conn.execute("PRAGMA table_info(research_attempts)")
                ):
                    with self._write_tx():
                        self._ensure_columns(
                            "research_attempts",
                            (("lease_generation", "INTEGER NOT NULL DEFAULT 0"),),
                        )
            except BaseException:
                self._conn.close()
                raise

    @classmethod
    def for_inspection(cls, path: Path) -> RuntimeStore:
        """Read an existing DB without migration, or use an empty transient projection."""
        if path.is_file():
            return cls(path, read_only=True)
        store = cls(Path(":memory:"))
        store.db_path = path
        store._configure_read_only_connection()
        store.read_only = True
        return store

    def _configure_read_only_connection(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA query_only=ON;")

    def _configure_connection(self) -> None:
        with self._lock:
            # Set busy_timeout FIRST so WAL mode acquisition waits instead of failing busy.
            self._conn.execute("PRAGMA busy_timeout=5000;")
            if str(self.db_path) != ":memory:":
                enable_sqlite_wal_mode(self._conn)
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")

    @contextmanager
    def _write_tx(self) -> Iterator[None]:
        """Acquire the process lock and run a single `BEGIN IMMEDIATE` transaction."""
        if self.read_only:
            raise sqlite3.OperationalError("Cannot execute write transaction on read-only store")
        with self._lock:
            is_outer = self._tx_depth == 0
            if is_outer:
                self._conn.execute("BEGIN IMMEDIATE")
            self._tx_depth += 1
            try:
                yield
                if is_outer and self._conn.in_transaction:
                    self._conn.execute("COMMIT")
            except BaseException:
                self._tx_depth -= 1
                if is_outer and self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            else:
                self._tx_depth -= 1

    def _table_columns(self, table: str) -> frozenset[str]:
        """Return cached column names for an allowlisted SQLite table via zero-row SELECT."""
        if table not in _ALLOWED_INTROSPECT_TABLES:
            raise ValueError(f"Unsupported table for column introspection: {table!r}")
        cached = self._table_columns_cache.get(table)
        if cached is not None:
            return cached
        cursor = self._conn.execute(f"SELECT * FROM {table} LIMIT 0")
        cols = frozenset(str(desc[0]) for desc in (cursor.description or ()))
        self._table_columns_cache[table] = cols
        return cols

    def _ensure_columns(
        self,
        table: str,
        columns: tuple[tuple[str, str], ...],
    ) -> None:
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        existing = {str(row["name"]) for row in rows}
        for col_name, col_def in columns:
            if col_name not in existing:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")

    def _schema_version(self) -> int:
        row = self._conn.execute("PRAGMA user_version;").fetchone()
        return int(row[0]) if row else 0

    def _reject_newer_schema_version(self, version: int) -> None:
        if version > LATEST_SCHEMA_VERSION:
            raise sqlite3.DatabaseError(
                f"Unsupported runtime database schema version v{version} for {self.db_path} "
                f"(expected <= v{LATEST_SCHEMA_VERSION}); refusing to open writer against "
                "a newer schema."
            )

    def _verify_v7_columns(self, schema_version: int) -> None:
        """Verify all `_V7_COLUMNS` tables and columns exist without acquiring a write lock."""
        missing_tables: list[str] = []
        missing_columns: list[str] = []
        for table, columns in _V7_COLUMNS.items():
            exists = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
            if exists is None:
                missing_tables.append(table)
                continue
            rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            existing = {str(row["name"]) for row in rows}
            for col_name, _col_def in columns:
                if col_name not in existing:
                    missing_columns.append(f"{table}.{col_name}")
        if missing_tables or missing_columns:
            details: list[str] = []
            if missing_tables:
                details.append(f"missing tables: {', '.join(missing_tables)}")
            if missing_columns:
                details.append(f"missing columns: {', '.join(missing_columns)}")
            raise sqlite3.DatabaseError(
                f"Incompatible runtime database schema for {self.db_path} "
                f"(v{schema_version}): {'; '.join(details)}."
            )

    def _verify_v8_schema(self, schema_version: int) -> None:
        """Verify all `_V8_COLUMNS` tables/columns and request_id index exist read-only."""
        missing_tables: list[str] = []
        missing_columns: list[str] = []
        for table, columns in _V8_COLUMNS.items():
            exists = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
            if exists is None:
                missing_tables.append(table)
                continue
            rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            existing = {str(row["name"]) for row in rows}
            for col_name, _col_def in columns:
                if col_name not in existing:
                    missing_columns.append(f"{table}.{col_name}")
        idx_exists = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?",
            (_V8_INDEX_NAME,),
        ).fetchone()
        missing_indexes = [] if idx_exists is not None else [_V8_INDEX_NAME]
        if missing_tables or missing_columns or missing_indexes:
            details: list[str] = []
            if missing_tables:
                details.append(f"missing tables: {', '.join(missing_tables)}")
            if missing_columns:
                details.append(f"missing columns: {', '.join(missing_columns)}")
            if missing_indexes:
                details.append(f"missing indexes: {', '.join(missing_indexes)}")
            raise sqlite3.DatabaseError(
                f"Incompatible runtime database schema for {self.db_path} "
                f"(v{schema_version}): {'; '.join(details)}."
            )

    def _verify_v9_schema(self, schema_version: int) -> None:
        """Verify all `_V9_COLUMNS` tables/columns, indexes, and unique constraints read-only."""
        missing_tables: list[str] = []
        missing_columns: list[str] = []
        for table, columns in _V9_COLUMNS.items():
            exists = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
            if exists is None:
                missing_tables.append(table)
                continue
            rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            existing = {str(row["name"]) for row in rows}
            for col_name, _col_def in columns:
                if col_name not in existing:
                    missing_columns.append(f"{table}.{col_name}")

        missing_indexes: list[str] = []
        for idx_name in _V9_INDEX_NAMES:
            idx_exists = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?",
                (idx_name,),
            ).fetchone()
            if idx_exists is None:
                missing_indexes.append(idx_name)

        missing_constraints: list[str] = []
        if "research_decisions" not in missing_tables:
            has_decision_sha_unique = False
            for idx_row in self._conn.execute("PRAGMA index_list(research_decisions)").fetchall():
                if not int(idx_row["unique"]):
                    continue
                idx_cols = [
                    str(col_row["name"])
                    for col_row in self._conn.execute(
                        f"PRAGMA index_info('{idx_row['name']}')"
                    ).fetchall()
                ]
                if idx_cols == ["decision_sha"]:
                    has_decision_sha_unique = True
                    break
            if not has_decision_sha_unique:
                missing_constraints.append("research_decisions.decision_sha UNIQUE")

        if missing_tables or missing_columns or missing_indexes or missing_constraints:
            details: list[str] = []
            if missing_tables:
                details.append(f"missing tables: {', '.join(missing_tables)}")
            if missing_columns:
                details.append(f"missing columns: {', '.join(missing_columns)}")
            if missing_indexes:
                details.append(f"missing indexes: {', '.join(missing_indexes)}")
            if missing_constraints:
                details.append(f"missing constraints: {', '.join(missing_constraints)}")
            raise sqlite3.DatabaseError(
                f"Incompatible runtime database schema for {self.db_path} "
                f"(v{schema_version}): {'; '.join(details)}."
            )

    def _migrate_schema(self) -> None:
        """Apply versioned `PRAGMA user_version` migrations atomically under `BEGIN IMMEDIATE`."""
        with self._lock:
            version = self._schema_version()
            self._reject_newer_schema_version(version)
            if version == LATEST_SCHEMA_VERSION:
                self._verify_v7_columns(version)
                self._verify_v8_schema(version)
                self._verify_v9_schema(version)
                return

        with self._write_tx():
            version = self._schema_version()
            self._reject_newer_schema_version(version)
            if version == LATEST_SCHEMA_VERSION:
                self._verify_v7_columns(version)
                self._verify_v8_schema(version)
                self._verify_v9_schema(version)
                return

            if version < 1:
                for stmt in _V1_DDL_STATEMENTS:
                    self._conn.execute(stmt)
                for table, cols in _V1_LEGACY_COLUMNS.items():
                    self._ensure_columns(table, cols)
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_specs_index_owner ON specs_index(owner)"
                )
                self._conn.execute("PRAGMA user_version = 1;")
                version = 1

            if version < 2:
                for table, cols in _V2_COLUMNS.items():
                    self._ensure_columns(table, cols)
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS run_counters (
                        name TEXT PRIMARY KEY,
                        value INTEGER NOT NULL
                    )
                    """
                )
                existing_run_rows = self._conn.execute("SELECT id FROM runs").fetchall()
                max_run_num = 0
                for row in existing_run_rows:
                    raw_id = str(row["id"])
                    if raw_id.startswith("run-") and raw_id[4:].isdigit():
                        max_run_num = max(max_run_num, int(raw_id[4:]))
                self._conn.execute(
                    """
                    INSERT INTO run_counters (name, value) VALUES ('run', ?)
                    ON CONFLICT(name) DO UPDATE SET value = MAX(value, excluded.value)
                    """,
                    (max_run_num,),
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS control_intents (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        kind TEXT NOT NULL,
                        spec_id TEXT NOT NULL,
                        payload_json TEXT NOT NULL DEFAULT '{}',
                        status TEXT NOT NULL DEFAULT 'pending',
                        error TEXT,
                        created_at TEXT NOT NULL,
                        processed_at TEXT
                    )
                    """
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_control_intents_status "
                    "ON control_intents(status, id)"
                )
                self._conn.execute("PRAGMA user_version = 2;")
                version = 2

            if version < 3:
                self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS verified_runs (run_id TEXT PRIMARY KEY "
                    "REFERENCES runs(id) ON DELETE CASCADE, fingerprint TEXT NOT NULL)"
                )
                self._conn.execute("PRAGMA user_version = 3;")
                version = 3

            if version < 4:
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS run_review_audit_state (
                        run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
                        final_audit_status TEXT NOT NULL DEFAULT 'not_required',
                        final_audit_head_sha TEXT,
                        final_audit_base_sha TEXT,
                        final_audit_policy_digest TEXT,
                        had_tier1_truncation INTEGER NOT NULL DEFAULT 0,
                        reviewed_tree_oids_json TEXT NOT NULL DEFAULT '{}',
                        omitted_tier1_files_json TEXT NOT NULL DEFAULT '[]',
                        omitted_tier1_intervals_json TEXT NOT NULL DEFAULT '{}',
                        claim_revision INTEGER NOT NULL DEFAULT 0,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                self._conn.execute("PRAGMA user_version = 4;")
                version = 4

            if version < 5:
                for table, cols in _V5_COLUMNS.items():
                    self._ensure_columns(table, cols)
                self._conn.execute("PRAGMA user_version = 5;")
                version = 5

            if version < 6:
                for table, cols in _V6_COLUMNS.items():
                    self._ensure_columns(table, cols)
                self._conn.execute("PRAGMA user_version = 6;")
                version = 6

            if version < 7:
                for table, cols in _V7_COLUMNS.items():
                    self._ensure_columns(table, cols)
                self._verify_v7_columns(7)
                self._conn.execute("PRAGMA user_version = 7;")
                version = 7

            if version < 8:
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS spec_controls (
                        spec_id TEXT PRIMARY KEY,
                        held INTEGER NOT NULL DEFAULT 0,
                        hold_reason TEXT,
                        held_by TEXT,
                        forced_verify_profile TEXT,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                self._ensure_columns("control_intents", _V8_COLUMNS["control_intents"])
                self._conn.execute(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS {_V8_INDEX_NAME} "
                    "ON control_intents (kind, spec_id, request_id) "
                    "WHERE request_id IS NOT NULL"
                )
                self._verify_v7_columns(8)
                self._verify_v8_schema(8)
                self._conn.execute("PRAGMA user_version = 8;")
                version = 8

            if version < 9:
                self._ensure_columns("specs_index", _V9_SPECS_INDEX_COLUMNS)
                for stmt in _V9_DDL_STATEMENTS:
                    self._conn.execute(stmt)
                self._verify_v7_columns(9)
                self._verify_v8_schema(9)
                self._verify_v9_schema(9)
                self._conn.execute("PRAGMA user_version = 9;")
                version = 9
            else:
                self._verify_v7_columns(version)
                self._verify_v8_schema(version)
                self._verify_v9_schema(version)

            self._table_columns_cache.clear()

    @staticmethod
    def _row_to_review_audit_state(row: sqlite3.Row) -> RunReviewAuditState:
        keys = set(row.keys())
        raw_status = str(row["final_audit_status"] or FinalAuditStatus.NOT_REQUIRED.value)
        if raw_status in FinalAuditStatus._value2member_map_:
            status = FinalAuditStatus(raw_status)
        else:
            status = FinalAuditStatus.INCOMPLETE

        reviewed_tree_oids: dict[str, int] = {}
        try:
            parsed_oids = json.loads(row["reviewed_tree_oids_json"] or "{}")
            if isinstance(parsed_oids, dict):
                for oid, rnd in parsed_oids.items():
                    if isinstance(oid, str) and isinstance(rnd, int) and not isinstance(rnd, bool):
                        reviewed_tree_oids[oid] = rnd
        except (ValueError, TypeError):
            reviewed_tree_oids = {}

        omitted_files: list[str] = []
        if "omitted_tier1_files_json" in keys:
            try:
                parsed_files = json.loads(row["omitted_tier1_files_json"] or "[]")
                if isinstance(parsed_files, list):
                    omitted_files = [str(item) for item in parsed_files if str(item).strip()]
            except (ValueError, TypeError):
                omitted_files = []

        omitted_intervals: dict[str, list[tuple[int, int]]] = {}
        if "omitted_tier1_intervals_json" in keys:
            try:
                parsed_iv = json.loads(row["omitted_tier1_intervals_json"] or "{}")
                if isinstance(parsed_iv, dict):
                    for fpath, pairs in parsed_iv.items():
                        if not isinstance(fpath, str) or not isinstance(pairs, list):
                            continue
                        clean_pairs: list[tuple[int, int]] = []
                        for pair in pairs:
                            if (
                                isinstance(pair, (list, tuple))
                                and len(pair) == 2
                                and isinstance(pair[0], int)
                                and isinstance(pair[1], int)
                                and not isinstance(pair[0], bool)
                                and not isinstance(pair[1], bool)
                                and pair[1] > pair[0] >= 0
                            ):
                                clean_pairs.append((pair[0], pair[1]))
                        if clean_pairs:
                            omitted_intervals[fpath] = clean_pairs
            except (ValueError, TypeError):
                omitted_intervals = {}

        claim_rev = int(row["claim_revision"]) if "claim_revision" in keys else 0
        return RunReviewAuditState(
            run_id=str(row["run_id"]),
            final_audit_status=status,
            final_audit_head_sha=row["final_audit_head_sha"],
            final_audit_base_sha=row["final_audit_base_sha"],
            final_audit_policy_digest=row["final_audit_policy_digest"],
            had_tier1_truncation=bool(row["had_tier1_truncation"]),
            reviewed_tree_oids=reviewed_tree_oids,
            omitted_tier1_files=omitted_files,
            omitted_tier1_intervals=omitted_intervals,
            claim_revision=claim_rev,
            updated_at=str(row["updated_at"]),
        )

    def _get_review_audit_state_in_lock(self, run_id: str) -> RunReviewAuditState:
        try:
            row = self._conn.execute(
                "SELECT * FROM run_review_audit_state WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return RunReviewAuditState(run_id=run_id)
            raise
        if row is None:
            return RunReviewAuditState(run_id=run_id)
        return self._row_to_review_audit_state(row)

    def get_review_audit_state(self, run_id: str) -> RunReviewAuditState:
        """Read durable run-scoped audit state (graceful default on pre-v4 `mode=ro` DBs)."""
        with self._lock:
            return self._get_review_audit_state_in_lock(run_id)

    def _upsert_review_audit_state_in_tx(self, state: RunReviewAuditState) -> RunReviewAuditState:
        now = utc_now_iso()
        updated = state.model_copy(update={"updated_at": now})
        intervals_payload = {
            path: [[start, end] for start, end in pairs]
            for path, pairs in updated.omitted_tier1_intervals.items()
        }
        self._conn.execute(
            """
            INSERT INTO run_review_audit_state (
                run_id,
                final_audit_status,
                final_audit_head_sha,
                final_audit_base_sha,
                final_audit_policy_digest,
                had_tier1_truncation,
                reviewed_tree_oids_json,
                omitted_tier1_files_json,
                omitted_tier1_intervals_json,
                claim_revision,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id) DO UPDATE SET
                final_audit_status=excluded.final_audit_status,
                final_audit_head_sha=excluded.final_audit_head_sha,
                final_audit_base_sha=excluded.final_audit_base_sha,
                final_audit_policy_digest=excluded.final_audit_policy_digest,
                had_tier1_truncation=excluded.had_tier1_truncation,
                reviewed_tree_oids_json=excluded.reviewed_tree_oids_json,
                omitted_tier1_files_json=excluded.omitted_tier1_files_json,
                omitted_tier1_intervals_json=excluded.omitted_tier1_intervals_json,
                claim_revision=excluded.claim_revision,
                updated_at=excluded.updated_at
            """,
            (
                updated.run_id,
                updated.final_audit_status.value,
                updated.final_audit_head_sha,
                updated.final_audit_base_sha,
                updated.final_audit_policy_digest,
                int(updated.had_tier1_truncation),
                json.dumps(updated.reviewed_tree_oids, sort_keys=True),
                json.dumps(updated.omitted_tier1_files),
                json.dumps(intervals_payload, sort_keys=True),
                updated.claim_revision,
                updated.updated_at,
            ),
        )
        return updated

    def record_reviewed_tree_oid(
        self, run_id: str, tree_oid: str, round_num: int
    ) -> RunReviewAuditState:
        """Persist a committed tree OID into the run's durable reviewed tree-OID history."""
        with self._write_tx():
            state = self._get_review_audit_state_in_lock(run_id)
            merged_oids = dict(state.reviewed_tree_oids)
            merged_oids.setdefault(tree_oid, int(round_num))
            return self._upsert_review_audit_state_in_tx(
                state.model_copy(update={"reviewed_tree_oids": merged_oids})
            )

    def record_tier1_truncation(
        self,
        run_id: str,
        *,
        truncated_files: Sequence[str] = (),
        omitted_intervals: Mapping[str, Sequence[tuple[int, int]]] | None = None,
    ) -> RunReviewAuditState:
        """Durably record that a review round for `run_id` encountered Tier-1 diff truncation."""
        with self._write_tx():
            state = self._get_review_audit_state_in_lock(run_id)
            merged_files = list(state.omitted_tier1_files)
            seen_files = set(merged_files)
            for item in truncated_files:
                cleaned = item.strip()
                if cleaned and cleaned not in seen_files:
                    seen_files.add(cleaned)
                    merged_files.append(cleaned)

            merged_intervals: dict[str, list[tuple[int, int]]] = {
                path: list(pairs) for path, pairs in state.omitted_tier1_intervals.items()
            }
            if omitted_intervals:
                for path, pairs in omitted_intervals.items():
                    clean_path = path.strip()
                    if not clean_path:
                        continue
                    existing = merged_intervals.setdefault(clean_path, [])
                    for start, end in pairs:
                        pair = (int(start), int(end))
                        if pair[1] > pair[0] >= 0 and pair not in existing:
                            existing.append(pair)
                    existing.sort()
                    if clean_path not in seen_files:
                        seen_files.add(clean_path)
                        merged_files.append(clean_path)

            return self._upsert_review_audit_state_in_tx(
                state.model_copy(
                    update={
                        "had_tier1_truncation": True,
                        "omitted_tier1_files": merged_files,
                        "omitted_tier1_intervals": merged_intervals,
                    }
                )
            )

    def claim_final_audit(
        self,
        run_id: str,
        *,
        head_sha: str,
        base_sha: str,
        policy_digest: str,
    ) -> FinalAuditClaimResult:
        """Retired CAS entrypoint: reads historical status without ever writing new claims."""
        _ = (head_sha, base_sha, policy_digest)
        state = self.get_review_audit_state(run_id)
        if state.final_audit_status == FinalAuditStatus.RUNNING:
            return FinalAuditClaimResult(
                outcome=FinalAuditClaimOutcome.AMBIGUOUS_RUNNING,
                revision=state.claim_revision,
                state=state,
            )
        if state.final_audit_status == FinalAuditStatus.INCOMPLETE:
            return FinalAuditClaimResult(
                outcome=FinalAuditClaimOutcome.PRIOR_INCOMPLETE,
                revision=state.claim_revision,
                state=state,
            )
        raise RuntimeError(
            "FINAL_BLOCKER_AUDIT CAS claims are retired; refusing to write new audit claim."
        )

    def complete_final_audit(
        self,
        run_id: str,
        *,
        status: FinalAuditStatus,
        expected_revision: int,
        head_sha: str | None = None,
        base_sha: str | None = None,
        policy_digest: str | None = None,
    ) -> RunReviewAuditState | None:
        """Retired CAS completion entrypoint: never writes new final-audit transitions."""
        _ = (run_id, status, expected_revision, head_sha, base_sha, policy_digest)
        raise RuntimeError(
            "FINAL_BLOCKER_AUDIT CAS completion is retired; refusing to write audit transition."
        )

    def record_verification(self, run_id: str, fingerprint: str) -> None:
        with self._write_tx():
            self._conn.execute(
                "INSERT OR REPLACE INTO verified_runs VALUES (?, ?)", (run_id, fingerprint)
            )

    def record_verification_if_current(
        self, run_id: str, fingerprint: str, *, spec_id: str, expected_profile: str | None
    ) -> bool:
        """Serialize qualification with both queued and directly applied escalations."""
        with self._write_tx():
            controls = self._get_spec_controls_in_lock(spec_id)
            if (
                controls.forced_verify_profile != expected_profile
                or self.has_pending_control_intent(spec_id, (ControlIntentKind.SET_VERIFY_PROFILE,))
            ):
                return False
            self.record_verification(run_id, fingerprint)
            return True

    def verification_matches(self, run_id: str, fingerprint: str) -> bool:
        with self._lock:
            return (
                self._conn.execute(
                    "SELECT 1 FROM verified_runs WHERE run_id=? AND fingerprint=?",
                    (run_id, fingerprint),
                ).fetchone()
                is not None
            )

    def schema_version(self) -> int:
        """Return current SQLite `PRAGMA user_version`."""
        with self._lock:
            return self._schema_version()

    def journal_mode(self) -> str:
        """Return active SQLite journal mode (expected `'wal'`)."""
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()

    def __enter__(self) -> RuntimeStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Specs Index
    # ------------------------------------------------------------------

    def upsert_spec(self, spec: SpecContract) -> None:
        """Insert or update a single `SpecContract` row in `specs_index`."""
        now = utc_now_iso()
        with self._write_tx():
            self._conn.execute(
                """
                INSERT INTO specs_index (
                    id, slug, title, kind, status, target_branch,
                    base_branch, promote_from, wait_for_branch_specs,
                    merge_strategy, integration_review, base_sync_strategy,
                    spec_review, spec_approved, depends_on_json,
                    allowed_paths_json, authorized_protected_paths_json,
                    verify_cmd, fast_verify_cmd, owner, reviewers_json, dispatch_mode,
                    coding_timeout_sec, review_timeout_sec, max_coding_continuations,
                    coding_model, coding_effort, review_model, review_effort,
                    research_json, provenance_from, seed_binding_json,
                    file_path, archived, body_markdown, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                ON CONFLICT(id) DO UPDATE SET
                    slug=excluded.slug,
                    title=excluded.title,
                    kind=excluded.kind,
                    status=excluded.status,
                    target_branch=excluded.target_branch,
                    base_branch=excluded.base_branch,
                    promote_from=excluded.promote_from,
                    wait_for_branch_specs=excluded.wait_for_branch_specs,
                    merge_strategy=excluded.merge_strategy,
                    integration_review=excluded.integration_review,
                    base_sync_strategy=excluded.base_sync_strategy,
                    spec_review=excluded.spec_review,
                    spec_approved=excluded.spec_approved,
                    depends_on_json=excluded.depends_on_json,
                    allowed_paths_json=excluded.allowed_paths_json,
                    authorized_protected_paths_json=excluded.authorized_protected_paths_json,
                    verify_cmd=excluded.verify_cmd,
                    fast_verify_cmd=excluded.fast_verify_cmd,
                    owner=excluded.owner,
                    reviewers_json=excluded.reviewers_json,
                    dispatch_mode=excluded.dispatch_mode,
                    coding_timeout_sec=excluded.coding_timeout_sec,
                    review_timeout_sec=excluded.review_timeout_sec,
                    max_coding_continuations=excluded.max_coding_continuations,
                    coding_model=excluded.coding_model,
                    coding_effort=excluded.coding_effort,
                    review_model=excluded.review_model,
                    review_effort=excluded.review_effort,
                    research_json=excluded.research_json,
                    provenance_from=excluded.provenance_from,
                    seed_binding_json=excluded.seed_binding_json,
                    file_path=excluded.file_path,
                    archived=excluded.archived,
                    body_markdown=excluded.body_markdown,
                    updated_at=excluded.updated_at
                """,
                (
                    spec.id,
                    spec.slug,
                    spec.title,
                    spec.kind.value,
                    spec.status.value,
                    spec.target_branch,
                    spec.base_branch,
                    spec.promote_from,
                    int(spec.wait_for_branch_specs),
                    spec.merge_strategy.value if spec.merge_strategy else None,
                    int(spec.integration_review),
                    spec.base_sync_strategy.value,
                    int(spec.spec_review),
                    int(spec.spec_approved),
                    json.dumps(spec.depends_on),
                    json.dumps(spec.allowed_paths),
                    json.dumps(spec.authorized_protected_paths),
                    spec.verify_cmd,
                    spec.fast_verify_cmd,
                    spec.owner,
                    json.dumps(spec.reviewers),
                    spec.dispatch_mode.value,
                    spec.coding_timeout_sec,
                    spec.review_timeout_sec,
                    spec.max_coding_continuations,
                    spec.coding_model,
                    spec.coding_effort.value if spec.coding_effort else None,
                    spec.review_model,
                    spec.review_effort.value if spec.review_effort else None,
                    spec.research.model_dump_json() if spec.research is not None else None,
                    spec.provenance_from,
                    spec.seed_binding.model_dump_json() if spec.seed_binding is not None else None,
                    spec.file_path,
                    int(spec.archived),
                    spec.body_markdown,
                    now,
                ),
            )

    def sync_specs(self, specs: list[SpecContract]) -> None:
        """Synchronize `specs_index` atomically with filesystem `specs`."""
        now = utc_now_iso()
        keep_ids = [spec.id for spec in specs]
        with self._write_tx():
            if keep_ids:
                placeholders = ",".join("?" for _ in keep_ids)
                self._conn.execute(
                    f"DELETE FROM specs_index WHERE id NOT IN ({placeholders})",
                    keep_ids,
                )
            else:
                self._conn.execute("DELETE FROM specs_index")

            for raw_spec in specs:
                spec = self._project_review_gate_status(raw_spec)
                self._conn.execute(
                    """
                    INSERT INTO specs_index (
                        id, slug, title, kind, status, target_branch,
                        base_branch, promote_from, wait_for_branch_specs,
                        merge_strategy, integration_review, base_sync_strategy,
                        spec_review, spec_approved, depends_on_json,
                        allowed_paths_json, authorized_protected_paths_json,
                        verify_cmd, fast_verify_cmd, owner, reviewers_json, dispatch_mode,
                        coding_timeout_sec, review_timeout_sec, max_coding_continuations,
                        coding_model, coding_effort, review_model, review_effort,
                        research_json, provenance_from, seed_binding_json,
                        file_path, archived, body_markdown, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )
                    ON CONFLICT(id) DO UPDATE SET
                        slug=excluded.slug,
                        title=excluded.title,
                        kind=excluded.kind,
                        status=excluded.status,
                        target_branch=excluded.target_branch,
                        base_branch=excluded.base_branch,
                        promote_from=excluded.promote_from,
                        wait_for_branch_specs=excluded.wait_for_branch_specs,
                        merge_strategy=excluded.merge_strategy,
                        integration_review=excluded.integration_review,
                        base_sync_strategy=excluded.base_sync_strategy,
                        spec_review=excluded.spec_review,
                        spec_approved=excluded.spec_approved,
                        depends_on_json=excluded.depends_on_json,
                        allowed_paths_json=excluded.allowed_paths_json,
                        authorized_protected_paths_json=excluded.authorized_protected_paths_json,
                        verify_cmd=excluded.verify_cmd,
                        fast_verify_cmd=excluded.fast_verify_cmd,
                        owner=excluded.owner,
                        reviewers_json=excluded.reviewers_json,
                        dispatch_mode=excluded.dispatch_mode,
                        coding_timeout_sec=excluded.coding_timeout_sec,
                        review_timeout_sec=excluded.review_timeout_sec,
                        max_coding_continuations=excluded.max_coding_continuations,
                        coding_model=excluded.coding_model,
                        coding_effort=excluded.coding_effort,
                        review_model=excluded.review_model,
                        review_effort=excluded.review_effort,
                        research_json=excluded.research_json,
                        provenance_from=excluded.provenance_from,
                        seed_binding_json=excluded.seed_binding_json,
                        file_path=excluded.file_path,
                        archived=excluded.archived,
                        body_markdown=excluded.body_markdown,
                        updated_at=excluded.updated_at
                    WHERE
                        specs_index.slug IS NOT excluded.slug
                        OR specs_index.title IS NOT excluded.title
                        OR specs_index.kind IS NOT excluded.kind
                        OR specs_index.status IS NOT excluded.status
                        OR specs_index.target_branch IS NOT excluded.target_branch
                        OR specs_index.base_branch IS NOT excluded.base_branch
                        OR specs_index.promote_from IS NOT excluded.promote_from
                        OR specs_index.wait_for_branch_specs IS NOT excluded.wait_for_branch_specs
                        OR specs_index.merge_strategy IS NOT excluded.merge_strategy
                        OR specs_index.integration_review IS NOT excluded.integration_review
                        OR specs_index.base_sync_strategy IS NOT excluded.base_sync_strategy
                        OR specs_index.spec_review IS NOT excluded.spec_review
                        OR specs_index.spec_approved IS NOT excluded.spec_approved
                        OR specs_index.depends_on_json IS NOT excluded.depends_on_json
                        OR specs_index.allowed_paths_json IS NOT excluded.allowed_paths_json
                        OR specs_index.authorized_protected_paths_json
                            IS NOT excluded.authorized_protected_paths_json
                        OR specs_index.verify_cmd IS NOT excluded.verify_cmd
                        OR specs_index.fast_verify_cmd IS NOT excluded.fast_verify_cmd
                        OR specs_index.owner IS NOT excluded.owner
                        OR specs_index.reviewers_json IS NOT excluded.reviewers_json
                        OR specs_index.dispatch_mode IS NOT excluded.dispatch_mode
                        OR specs_index.coding_timeout_sec IS NOT excluded.coding_timeout_sec
                        OR specs_index.review_timeout_sec IS NOT excluded.review_timeout_sec
                        OR specs_index.max_coding_continuations
                            IS NOT excluded.max_coding_continuations
                        OR specs_index.coding_model IS NOT excluded.coding_model
                        OR specs_index.coding_effort IS NOT excluded.coding_effort
                        OR specs_index.review_model IS NOT excluded.review_model
                        OR specs_index.review_effort IS NOT excluded.review_effort
                        OR specs_index.research_json IS NOT excluded.research_json
                        OR specs_index.provenance_from IS NOT excluded.provenance_from
                        OR specs_index.seed_binding_json IS NOT excluded.seed_binding_json
                        OR specs_index.file_path IS NOT excluded.file_path
                        OR specs_index.archived IS NOT excluded.archived
                        OR specs_index.body_markdown IS NOT excluded.body_markdown
                    """,
                    (
                        spec.id,
                        spec.slug,
                        spec.title,
                        spec.kind.value,
                        spec.status.value,
                        spec.target_branch,
                        spec.base_branch,
                        spec.promote_from,
                        int(spec.wait_for_branch_specs),
                        spec.merge_strategy.value if spec.merge_strategy else None,
                        int(spec.integration_review),
                        spec.base_sync_strategy.value,
                        int(spec.spec_review),
                        int(spec.spec_approved),
                        json.dumps(spec.depends_on),
                        json.dumps(spec.allowed_paths),
                        json.dumps(spec.authorized_protected_paths),
                        spec.verify_cmd,
                        spec.fast_verify_cmd,
                        spec.owner,
                        json.dumps(spec.reviewers),
                        spec.dispatch_mode.value,
                        spec.coding_timeout_sec,
                        spec.review_timeout_sec,
                        spec.max_coding_continuations,
                        spec.coding_model,
                        spec.coding_effort.value if spec.coding_effort else None,
                        spec.review_model,
                        spec.review_effort.value if spec.review_effort else None,
                        spec.research.model_dump_json() if spec.research is not None else None,
                        spec.provenance_from,
                        (
                            spec.seed_binding.model_dump_json()
                            if spec.seed_binding is not None
                            else None
                        ),
                        spec.file_path,
                        int(spec.archived),
                        spec.body_markdown,
                        now,
                    ),
                )

    @staticmethod
    def _row_to_spec(row: sqlite3.Row) -> SpecContract:
        keys = set(row.keys())
        raw_strategy = row["merge_strategy"]
        raw_coding_effort = row["coding_effort"] if "coding_effort" in keys else None
        raw_review_effort = row["review_effort"] if "review_effort" in keys else None
        raw_research_json = row["research_json"] if "research_json" in keys else None
        raw_provenance_from = row["provenance_from"] if "provenance_from" in keys else None
        raw_seed_binding_json = row["seed_binding_json"] if "seed_binding_json" in keys else None
        return SpecContract(
            id=row["id"],
            slug=row["slug"],
            title=row["title"],
            kind=SpecKind(row["kind"]),
            status=SpecStatus(row["status"]),
            target_branch=row["target_branch"],
            base_branch=row["base_branch"],
            promote_from=row["promote_from"],
            wait_for_branch_specs=bool(row["wait_for_branch_specs"]),
            merge_strategy=MergeStrategy(raw_strategy) if raw_strategy else None,
            integration_review=bool(row["integration_review"]),
            base_sync_strategy=BaseSyncStrategy(
                row["base_sync_strategy"] or BaseSyncStrategy.TRIAL_MERGE.value
            ),
            spec_review=bool(row["spec_review"]),
            spec_approved=bool(row["spec_approved"]),
            depends_on=json.loads(row["depends_on_json"]),
            allowed_paths=json.loads(row["allowed_paths_json"]),
            authorized_protected_paths=json.loads(row["authorized_protected_paths_json"]),
            verify_cmd=row["verify_cmd"],
            fast_verify_cmd=row["fast_verify_cmd"] if "fast_verify_cmd" in keys else None,
            owner=row["owner"],
            reviewers=json.loads(row["reviewers_json"] or "[]"),
            dispatch_mode=DispatchMode(row["dispatch_mode"] or DispatchMode.ANY.value),
            coding_timeout_sec=row["coding_timeout_sec"],
            review_timeout_sec=row["review_timeout_sec"],
            max_coding_continuations=row["max_coding_continuations"],
            coding_model=row["coding_model"] if "coding_model" in keys else None,
            coding_effort=ReasoningEffort(raw_coding_effort) if raw_coding_effort else None,
            review_model=row["review_model"] if "review_model" in keys else None,
            review_effort=ReasoningEffort(raw_review_effort) if raw_review_effort else None,
            research=(
                ResearchContract.model_validate_json(raw_research_json)
                if raw_research_json
                else None
            ),
            provenance_from=raw_provenance_from,
            seed_binding=(
                ResearchSeedBinding.model_validate_json(raw_seed_binding_json)
                if raw_seed_binding_json
                else None
            ),
            file_path=row["file_path"],
            archived=bool(row["archived"]),
            body_markdown=row["body_markdown"],
        )

    def list_indexed_specs(self) -> list[SpecContract]:
        """Return all specs currently cached in `specs_index` ordered by ID."""
        with self._lock:
            rows = self._conn.execute("SELECT * FROM specs_index ORDER BY id ASC").fetchall()
        return [self._row_to_spec(row) for row in rows]

    def get_indexed_spec(self, spec_id: str) -> SpecContract | None:
        """Return a single indexed spec by ID, or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM specs_index WHERE id = ?",
                (spec_id.strip().upper(),),
            ).fetchone()
        return self._row_to_spec(row) if row else None

    # ------------------------------------------------------------------
    # Runs, Leases, Timeline Steps & Review Findings
    # ------------------------------------------------------------------

    def next_run_id(self) -> str:
        """Preview the next sequential human-readable run identifier (`run-001`, ...) in O(1)."""
        with self._lock:
            row = self._conn.execute("SELECT value FROM run_counters WHERE name = 'run'").fetchone()
        current = int(row["value"]) if row else 0
        return f"run-{current + 1:03d}"

    def _allocate_run_id_in_tx(self) -> str:
        """Atomically increment and return the next `run-NNN` identifier in O(1)."""
        row = self._conn.execute(
            """
            INSERT INTO run_counters (name, value) VALUES ('run', 1)
            ON CONFLICT(name) DO UPDATE SET value = value + 1
            RETURNING value
            """
        ).fetchone()
        assert row is not None
        return f"run-{int(row['value']):03d}"

    def _sync_counter_for_run_id_in_tx(self, run_id: str) -> None:
        if run_id.startswith("run-") and run_id[4:].isdigit():
            num = int(run_id[4:])
            self._conn.execute(
                """
                INSERT INTO run_counters (name, value) VALUES ('run', ?)
                ON CONFLICT(name) DO UPDATE SET value = MAX(value, excluded.value)
                """,
                (num,),
            )

    def _insert_run_row(self, run: RunRecord) -> None:
        """Insert a `RunRecord` row into `runs` within an active write transaction."""
        self._conn.execute(
            """
            INSERT INTO runs (
                id, spec_id, phase, stage, branch_name, target_branch,
                worktree_path, base_sha, head_sha,
                autofix_round, max_autofix_rounds,
                pr_number, pr_url, pr_approved, merge_sha,
                needs_human_gate, status_reason, suggested_cli,
                executor_host, ade_provider, ade_workspace_ref, coding_session_ref,
                lessons_used_json, changed_files_json,
                coding_ms, review_ms, autofix_ms, verify_ms,
                had_human_intervention,
                boundary_check_json, boundary_approval_json, pause_revision,
                lease_expires_at, lease_owner_pid,
                started_at, updated_at, finished_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            """,
            (
                run.id,
                run.spec_id,
                run.phase.value,
                run.stage.value,
                run.branch_name,
                run.target_branch,
                run.worktree_path,
                run.base_sha,
                run.head_sha,
                run.autofix_round,
                run.max_autofix_rounds,
                run.pr_number,
                run.pr_url,
                int(run.pr_approved),
                run.merge_sha,
                run.needs_human_gate.value if run.needs_human_gate else None,
                run.status_reason,
                run.suggested_cli,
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
                int(run.had_human_intervention),
                run.boundary_check.model_dump_json() if run.boundary_check is not None else None,
                (
                    run.boundary_approval.model_dump_json()
                    if run.boundary_approval is not None
                    else None
                ),
                int(run.pause_revision),
                run.lease_expires_at,
                run.lease_owner_pid,
                run.started_at,
                run.updated_at,
                run.finished_at,
            ),
        )
        self._sync_counter_for_run_id_in_tx(run.id)

    def create_run(self, run: RunRecord) -> RunRecord:
        """Insert a new `RunRecord` row into `runs`."""
        with self._write_tx():
            self._insert_run_row(run)
        return run

    def claim_and_create_run(
        self,
        *,
        spec_id: str,
        phase: RunPhase,
        branch_name: str,
        target_branch: str,
        max_autofix_rounds: int,
        lessons_used: list[str] | None = None,
        stage: RunStage = RunStage.FULL,
        executor_host: str | None = None,
        lease_ttl_sec: float | int = DEFAULT_RUN_LEASE_TTL_SEC,
        lease_owner_pid: int | None = None,
        allow_resumable_needs_human: bool = False,
        resumable_gates: frozenset[NeedsHumanGate] | set[NeedsHumanGate] | None = None,
    ) -> RunRecord | None:
        """Atomically claim `spec_id`, allocate `run-NNN` in O(1), and insert a new `RunRecord`.

        - Blocks re-claiming `RunPhase.MERGED`.
        - Blocks live transient runs whose lease has not expired.
        - Reclaims stale transient runs whose `lease_expires_at < now` (marking them `ABORTED`).
        - Allows claiming over `RunPhase.HANDED_OFF` and `RunPhase.ABORTED`.
        - Only delivery gates are resumable, subject to the caller's resume policy.
        - Records `lease_expires_at` and `lease_owner_pid` under `BEGIN IMMEDIATE`.
        """
        normalized_spec_id = spec_id.strip().upper()
        now_dt = datetime.now(UTC)
        now = _format_utc_iso(now_dt)
        owner_pid = os.getpid() if lease_owner_pid is None else lease_owner_pid
        lease_expires_at = _format_utc_iso(now_dt + timedelta(seconds=float(lease_ttl_sec)))

        reclaimed_event: RuntimeEvent | None = None
        reclaimed_subscribers: list[
            tuple[asyncio.AbstractEventLoop, asyncio.Queue[RuntimeEvent]]
        ] = []

        with self._write_tx():
            # Never start ordinary coding/converge runs on a research-enabled Spec or one with
            # a live research attempt.
            indexed_research = self._conn.execute(
                "SELECT research_json FROM specs_index WHERE id = ?",
                (normalized_spec_id,),
            ).fetchone()
            if indexed_research is not None and indexed_research["research_json"] is not None:
                return None

            live_research = self._conn.execute(
                """
                SELECT 1
                FROM research_attempts
                WHERE spec_id = ?
                  AND substate NOT IN ('decided', 'cancelled', 'failed', 'closed')
                LIMIT 1
                """,
                (normalized_spec_id,),
            ).fetchone()
            if live_research is not None:
                return None

            latest_row = self._conn.execute(
                """
                SELECT id, phase, needs_human_gate, lease_expires_at
                FROM runs
                WHERE spec_id = ?
                ORDER BY rowid DESC
                LIMIT 1
                """,
                (normalized_spec_id,),
            ).fetchone()

            if latest_row is not None:
                latest_phase = RunPhase(latest_row["phase"])
                if latest_phase in {
                    RunPhase.MERGED,
                    RunPhase.RESEARCH_CLOSED,
                    RunPhase.RESEARCHING,
                }:
                    return None

                if latest_phase.is_transient:
                    raw_expiry = latest_row["lease_expires_at"]
                    expiry_dt = parse_iso_utc(raw_expiry)
                    if expiry_dt is None or expiry_dt >= now_dt:
                        return None
                    # Lease expired: reclaim by aborting the stale run & lingering steps atomically.
                    reclaimed_id = str(latest_row["id"])
                    reclaim_msg = "Run lease expired before completion; reclaimed."
                    self._conn.execute(
                        """
                        UPDATE runs
                        SET phase = ?, status_reason = ?, updated_at = ?, finished_at = ?
                        WHERE id = ?
                        """,
                        (
                            RunPhase.ABORTED.value,
                            reclaim_msg,
                            now,
                            now,
                            reclaimed_id,
                        ),
                    )
                    self._fail_running_steps_in_tx(
                        reclaimed_id,
                        summary_suffix=" (lease expired; reclaimed)",
                        finished_at=now,
                    )
                    reclaimed_event = self._insert_event(
                        "run.aborted",
                        reclaim_msg,
                        normalized_spec_id,
                        reclaimed_id,
                        {"reason": "lease_expired"},
                    )
                    reclaimed_subscribers = list(self._subscribers)
                elif latest_phase == RunPhase.NEEDS_HUMAN:
                    raw_gate = latest_row["needs_human_gate"]
                    latest_gate = NeedsHumanGate(raw_gate) if raw_gate else None
                    if latest_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED:
                        return None
                    if not allow_resumable_needs_human and resumable_gates is None:
                        return None
                    if resumable_gates is not None and latest_gate not in resumable_gates:
                        return None

            run_id = self._allocate_run_id_in_tx()
            run = RunRecord(
                id=run_id,
                spec_id=normalized_spec_id,
                phase=phase,
                stage=stage,
                branch_name=branch_name,
                target_branch=target_branch,
                max_autofix_rounds=max_autofix_rounds,
                executor_host=executor_host,
                lessons_used=list(lessons_used or []),
                lease_expires_at=lease_expires_at,
                lease_owner_pid=owner_pid,
                started_at=now,
                updated_at=now,
            )
            self._insert_run_row(run)

        if reclaimed_event is not None:
            self._broadcast_event(reclaimed_subscribers, reclaimed_event)
        return run

    def _broadcast_event(
        self,
        subscribers_snapshot: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[RuntimeEvent]]],
        event: RuntimeEvent,
    ) -> None:
        dead_subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[RuntimeEvent]]] = []
        for loop, queue in subscribers_snapshot:
            if loop.is_closed():
                dead_subscribers.append((loop, queue))
                continue
            try:
                loop.call_soon_threadsafe(_enqueue_bounded, queue, event)
            except RuntimeError:
                dead_subscribers.append((loop, queue))

        if dead_subscribers:
            with self._lock:
                for entry in dead_subscribers:
                    self._subscribers.discard(entry)

    def claim_boundary_resume(
        self,
        *,
        intent_id: int,
        spec_id: str,
        run_id: str,
        expected_pause_revision: int,
        expected_head_sha: str,
        grant: BoundaryApprovalGrant,
        actor: str | None = None,
        request_id: str | None = None,
        lease_ttl_sec: float | int = DEFAULT_RUN_LEASE_TTL_SEC,
        lease_owner_pid: int | None = None,
    ) -> tuple[RunRecord, RuntimeEvent] | None:
        """Atomically consume an `APPROVE_BOUNDARY` intent and resume the exact paused `run_id`.

        Inside ONE `BEGIN IMMEDIATE` transaction:
        - Verifies the intent is `PENDING` for `(spec_id, approve_boundary)`.
        - Verifies `run_id` is the latest run for `spec_id` and still paused at
          `(NEEDS_HUMAN, PATH_BOUNDARY_VIOLATION, expected_head_sha, expected_pause_revision)`
          with a waivable `boundary_check` and zero `nonwaivable_reasons`.
        - Marks the intent `APPLIED`, persists `boundary_approval`, transitions `run_id` to
          `IN_REVIEW` with a fresh lease, clears stale gate/CLI/finished fields, sets
          `had_human_intervention = True`, and records `run.boundary_approved` exactly once.
        """
        normalized_spec_id = spec_id.strip().upper()
        normalized_sha = expected_head_sha.strip()
        now_dt = datetime.now(UTC)
        now = _format_utc_iso(now_dt)
        owner_pid = os.getpid() if lease_owner_pid is None else lease_owner_pid
        lease_expires_at = _format_utc_iso(now_dt + timedelta(seconds=float(lease_ttl_sec)))
        approved_paths = sorted(entry.path for entry in grant.approved_entries)
        event_msg = (
            f"Boundary approval consumed for {normalized_spec_id} ({run_id}) at "
            f"{grant.head_sha[:8]} ({len(approved_paths)} literal path(s) waived)."
        )

        with self._write_tx():
            intent_row = self._conn.execute(
                "SELECT id, kind, spec_id, status, payload_json, request_id, actor "
                "FROM control_intents WHERE id = ?",
                (int(intent_id),),
            ).fetchone()
            if (
                intent_row is None
                or str(intent_row["status"]) != ControlIntentStatus.PENDING.value
                or str(intent_row["kind"]) != ControlIntentKind.APPROVE_BOUNDARY.value
                or str(intent_row["spec_id"]).strip().upper() != normalized_spec_id
            ):
                return None

            # An intent may expire while acquiring fc/state or waiting for the writer.
            intent_payload = json.loads(intent_row["payload_json"] or "{}")
            expires_at = intent_payload.get("expires_at")
            if expires_at is not None:
                expiry = parse_iso_utc(str(expires_at))
                if expiry is None or expiry <= datetime.now(UTC):
                    return None

            resolved_actor = intent_row["actor"] if intent_row["actor"] is not None else actor
            resolved_request_id = (
                intent_row["request_id"] if intent_row["request_id"] is not None else request_id
            )
            event_payload: dict[str, Any] = {
                "intent_id": int(intent_id),
                "run_id": run_id,
                "pause_revision": int(expected_pause_revision),
                "base_sha": grant.base_sha,
                "head_sha": grant.head_sha,
                "spec_sha": grant.spec_sha,
                "policy_digest": grant.policy_digest,
                "approved_paths": approved_paths,
                "actor": resolved_actor,
                "request_id": resolved_request_id,
            }

            latest_row = self._conn.execute(
                "SELECT * FROM runs WHERE spec_id = ? ORDER BY rowid DESC LIMIT 1",
                (normalized_spec_id,),
            ).fetchone()
            if latest_row is None:
                return None
            latest_run = self._row_to_run(latest_row)
            if (
                latest_run.id != run_id
                or latest_run.phase != RunPhase.NEEDS_HUMAN
                or latest_run.needs_human_gate != NeedsHumanGate.PATH_BOUNDARY_VIOLATION
                or latest_run.head_sha != normalized_sha
                or latest_run.pause_revision != int(expected_pause_revision)
                or latest_run.boundary_check is None
                or not latest_run.boundary_check.waivable
                or bool(latest_run.boundary_check.nonwaivable_reasons)
            ):
                return None

            intent_cursor = self._conn.execute(
                """
                UPDATE control_intents
                SET status = ?, error = NULL, processed_at = ?
                WHERE id = ? AND status = ?
                """,
                (
                    ControlIntentStatus.APPLIED.value,
                    now,
                    int(intent_id),
                    ControlIntentStatus.PENDING.value,
                ),
            )
            if intent_cursor.rowcount != 1:
                return None

            run_cursor = self._conn.execute(
                """
                UPDATE runs
                SET phase = ?,
                    boundary_approval_json = ?,
                    needs_human_gate = NULL,
                    suggested_cli = NULL,
                    status_reason = ?,
                    finished_at = NULL,
                    had_human_intervention = 1,
                    lease_expires_at = ?,
                    lease_owner_pid = ?,
                    updated_at = ?
                WHERE id = ?
                  AND phase = ?
                  AND needs_human_gate = ?
                  AND head_sha = ?
                  AND pause_revision = ?
                """,
                (
                    RunPhase.IN_REVIEW.value,
                    grant.model_dump_json(),
                    f"Boundary waiver approved at {grant.head_sha[:8]}; resuming review.",
                    lease_expires_at,
                    owner_pid,
                    now,
                    run_id,
                    RunPhase.NEEDS_HUMAN.value,
                    NeedsHumanGate.PATH_BOUNDARY_VIOLATION.value,
                    normalized_sha,
                    int(expected_pause_revision),
                ),
            )
            if run_cursor.rowcount != 1:
                raise sqlite3.IntegrityError(
                    f"Concurrent modification detected during claim_boundary_resume({run_id})"
                )

            ev_cursor = self._conn.execute(
                """
                INSERT INTO events (event_type, spec_id, run_id, message, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    "run.boundary_approved",
                    normalized_spec_id,
                    run_id,
                    event_msg,
                    json.dumps(event_payload),
                    now,
                ),
            )
            event_id = int(ev_cursor.lastrowid or 0)
            updated_row = self._conn.execute(
                "SELECT * FROM runs WHERE id = ?",
                (run_id,),
            ).fetchone()
            assert updated_row is not None
            resumed_run = self._row_to_run(updated_row)
            subscribers_snapshot = list(self._subscribers)

        event = RuntimeEvent(
            id=event_id,
            event_type="run.boundary_approved",
            spec_id=normalized_spec_id,
            run_id=run_id,
            message=event_msg,
            payload=event_payload,
            created_at=now,
        )
        self._broadcast_event(subscribers_snapshot, event)
        return resumed_run, event

    def renew_run_lease(
        self,
        run_id: str,
        ttl_sec: float | int = DEFAULT_RUN_LEASE_TTL_SEC,
        *,
        owner_pid: int | None = None,
    ) -> RunRecord | None:
        """Conditionally extend lease only for matching `(run_id, lease_owner_pid, transient)`."""
        now_dt = datetime.now(UTC)
        now = _format_utc_iso(now_dt)
        new_expiry = _format_utc_iso(now_dt + timedelta(seconds=float(ttl_sec)))
        resolved_pid = os.getpid() if owner_pid is None else owner_pid
        transient_phases = tuple(phase.value for phase in RunPhase if phase.is_transient)
        placeholders = ",".join("?" for _ in transient_phases)
        with self._write_tx():
            cursor = self._conn.execute(
                f"""
                UPDATE runs
                SET lease_expires_at = ?, updated_at = ?
                WHERE id = ?
                  AND lease_owner_pid = ?
                  AND phase IN ({placeholders})
                """,
                (new_expiry, now, run_id, resolved_pid, *transient_phases),
            )
            if cursor.rowcount == 0:
                return None
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            return self._row_to_run(row) if row else None

    def reserve_merge(self, run: RunRecord, *, expected_profile: str | None) -> RunRecord | None:
        """Compare the approved controls and reserve landing in one writer transaction."""
        with self._write_tx():
            controls = self._get_spec_controls_in_lock(run.spec_id)
            if (
                controls.held
                or controls.forced_verify_profile != expected_profile
                or self.has_pending_control_intent(
                    run.spec_id, (ControlIntentKind.HOLD, ControlIntentKind.SET_VERIFY_PROFILE)
                )
            ):
                return None
            return self.update_run(run.model_copy(update={"phase": RunPhase.MERGING}))

    def update_run(self, run: RunRecord, *, preserve_newer_lease: bool = True) -> RunRecord:
        """Persist updates to an existing `RunRecord` without clobbering a newer lease."""
        updated = run.model_copy(update={"updated_at": utc_now_iso()})
        with self._write_tx():
            if (
                updated.phase != RunPhase.ABORTED
                and self._conn.execute(
                    "SELECT 1 FROM runs WHERE id=? AND phase=? AND status_reason=?",
                    (
                        updated.id,
                        RunPhase.ABORTED.value,
                        "Run lease expired before completion; reclaimed.",
                    ),
                ).fetchone()
            ):
                raise ValueError(f"Refusing stale update of reclaimed run {updated.id}")
            effective_lease_expires = updated.lease_expires_at
            effective_lease_pid = updated.lease_owner_pid
            effective_pause_revision = int(updated.pause_revision)
            if updated.phase == RunPhase.MERGING:
                effective_lease_expires = _format_utc_iso(
                    datetime.now(UTC) + timedelta(seconds=DEFAULT_RUN_LEASE_TTL_SEC)
                )
                effective_lease_pid = os.getpid()
                preserve_newer_lease = False
            existing_row = self._conn.execute(
                "SELECT phase, pause_revision, lease_expires_at, lease_owner_pid "
                "FROM runs WHERE id = ?",
                (updated.id,),
            ).fetchone()
            if existing_row is not None:
                prev_phase = RunPhase(existing_row["phase"])
                db_pause_rev = int(existing_row["pause_revision"] or 0)
                effective_pause_revision = max(effective_pause_revision, db_pause_rev)
                if updated.phase == RunPhase.NEEDS_HUMAN and prev_phase != RunPhase.NEEDS_HUMAN:
                    effective_pause_revision = max(effective_pause_revision, db_pause_rev + 1)
                if preserve_newer_lease:
                    db_exp = existing_row["lease_expires_at"]
                    db_pid = existing_row["lease_owner_pid"]
                    if db_exp is not None:
                        db_dt = parse_iso_utc(db_exp)
                        upd_dt = parse_iso_utc(updated.lease_expires_at)
                        if db_dt is not None and (upd_dt is None or db_dt > upd_dt):
                            effective_lease_expires = str(db_exp)
                            if db_pid is not None:
                                effective_lease_pid = int(db_pid)
                    if effective_lease_pid is None and db_pid is not None:
                        effective_lease_pid = int(db_pid)

            self._conn.execute(
                """
                UPDATE runs SET
                    phase=?,
                    stage=?,
                    branch_name=?,
                    target_branch=?,
                    worktree_path=?,
                    base_sha=?,
                    head_sha=?,
                    autofix_round=?,
                    max_autofix_rounds=?,
                    pr_number=?,
                    pr_url=?,
                    pr_approved=?,
                    merge_sha=?,
                    needs_human_gate=?,
                    status_reason=?,
                    suggested_cli=?,
                    executor_host=?,
                    ade_provider=?,
                    ade_workspace_ref=?,
                    coding_session_ref=?,
                    lessons_used_json=?,
                    changed_files_json=?,
                    coding_ms=?,
                    review_ms=?,
                    autofix_ms=?,
                    verify_ms=?,
                    had_human_intervention=?,
                    boundary_check_json=?,
                    boundary_approval_json=?,
                    pause_revision=?,
                    lease_expires_at=?,
                    lease_owner_pid=?,
                    updated_at=?,
                    finished_at=?
                WHERE id=?
                """,
                (
                    updated.phase.value,
                    updated.stage.value,
                    updated.branch_name,
                    updated.target_branch,
                    updated.worktree_path,
                    updated.base_sha,
                    updated.head_sha,
                    updated.autofix_round,
                    updated.max_autofix_rounds,
                    updated.pr_number,
                    updated.pr_url,
                    int(updated.pr_approved),
                    updated.merge_sha,
                    updated.needs_human_gate.value if updated.needs_human_gate else None,
                    updated.status_reason,
                    updated.suggested_cli,
                    updated.executor_host,
                    updated.ade_provider,
                    updated.ade_workspace_ref,
                    updated.coding_session_ref,
                    json.dumps(updated.lessons_used),
                    json.dumps(updated.changed_files),
                    updated.coding_ms,
                    updated.review_ms,
                    updated.autofix_ms,
                    updated.verify_ms,
                    int(updated.had_human_intervention),
                    (
                        updated.boundary_check.model_dump_json()
                        if updated.boundary_check is not None
                        else None
                    ),
                    (
                        updated.boundary_approval.model_dump_json()
                        if updated.boundary_approval is not None
                        else None
                    ),
                    effective_pause_revision,
                    effective_lease_expires,
                    effective_lease_pid,
                    updated.updated_at,
                    updated.finished_at,
                    updated.id,
                ),
            )
            if updated.phase == RunPhase.MERGED:
                self._clear_spec_hold_in_tx(updated.spec_id, now=updated.updated_at)
        return updated.model_copy(
            update={
                "lease_expires_at": effective_lease_expires,
                "lease_owner_pid": effective_lease_pid,
                "pause_revision": effective_pause_revision,
            }
        )

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> RunRecord:
        keys = set(row.keys())
        gate_raw = row["needs_human_gate"]
        stage_raw = row["stage"]

        boundary_check: PathBoundaryCheck | None = None
        if "boundary_check_json" in keys and row["boundary_check_json"]:
            try:
                boundary_check = PathBoundaryCheck.model_validate_json(row["boundary_check_json"])
            except (ValueError, TypeError):
                boundary_check = None

        boundary_approval: BoundaryApprovalGrant | None = None
        if "boundary_approval_json" in keys and row["boundary_approval_json"]:
            try:
                boundary_approval = BoundaryApprovalGrant.model_validate_json(
                    row["boundary_approval_json"]
                )
            except (ValueError, TypeError):
                boundary_approval = None

        pause_revision = (
            int(row["pause_revision"])
            if "pause_revision" in keys and row["pause_revision"] is not None
            else 0
        )
        return RunRecord(
            id=row["id"],
            spec_id=row["spec_id"],
            phase=RunPhase(row["phase"]),
            stage=RunStage(stage_raw) if stage_raw else RunStage.FULL,
            branch_name=row["branch_name"],
            target_branch=row["target_branch"],
            worktree_path=row["worktree_path"],
            base_sha=row["base_sha"],
            head_sha=row["head_sha"],
            autofix_round=int(row["autofix_round"]),
            max_autofix_rounds=int(row["max_autofix_rounds"]),
            pr_number=row["pr_number"],
            pr_url=row["pr_url"],
            pr_approved=bool(row["pr_approved"]),
            merge_sha=row["merge_sha"],
            needs_human_gate=NeedsHumanGate(gate_raw) if gate_raw else None,
            status_reason=row["status_reason"],
            suggested_cli=row["suggested_cli"],
            executor_host=row["executor_host"],
            ade_provider=row["ade_provider"],
            ade_workspace_ref=row["ade_workspace_ref"],
            coding_session_ref=row["coding_session_ref"],
            lessons_used=json.loads(row["lessons_used_json"]),
            changed_files=json.loads(row["changed_files_json"]),
            coding_ms=int(row["coding_ms"]),
            review_ms=int(row["review_ms"]),
            autofix_ms=int(row["autofix_ms"]),
            verify_ms=int(row["verify_ms"]),
            had_human_intervention=(
                bool(row["had_human_intervention"]) if "had_human_intervention" in keys else False
            ),
            boundary_check=boundary_check,
            boundary_approval=boundary_approval,
            pause_revision=pause_revision,
            lease_expires_at=row["lease_expires_at"] if "lease_expires_at" in keys else None,
            lease_owner_pid=row["lease_owner_pid"] if "lease_owner_pid" in keys else None,
            started_at=row["started_at"],
            updated_at=row["updated_at"],
            finished_at=row["finished_at"],
        )

    def get_run(self, run_id: str) -> RunRecord | None:
        """Fetch a single `RunRecord` by ID."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return self._row_to_run(row) if row else None

    def list_runs(
        self,
        *,
        spec_id: str | None = None,
        spec_ids: Sequence[str] | None = None,
        phases: list[RunPhase] | None = None,
        limit: int | None = None,
        chunk_size: int = BULK_QUERY_CHUNK_SIZE,
    ) -> list[RunRecord]:
        """List runs newest-first, optionally filtered by `spec_id`/`spec_ids`, `phases`/`limit`."""
        if chunk_size <= 0:
            raise ValueError(f"chunk_size must be positive, got {chunk_size}")
        if limit is not None and limit <= 0:
            return []

        phase_values = list(dict.fromkeys(phase.value for phase in phases)) if phases else []
        if phases is not None and not phase_values:
            return []

        if spec_ids is not None:
            clean_specs = _dedupe_non_empty([s.upper() for s in spec_ids])
            if spec_id is not None:
                target = spec_id.strip().upper()
                clean_specs = [s for s in clean_specs if s == target]
            if not clean_specs:
                return []

            ordered_pairs: list[tuple[int, RunRecord]] = []
            with self._lock:
                for idx in range(0, len(clean_specs), chunk_size):
                    chunk = clean_specs[idx : idx + chunk_size]
                    clauses = [f"spec_id IN ({','.join('?' for _ in chunk)})"]
                    params: list[Any] = list(chunk)
                    if phase_values:
                        clauses.append(f"phase IN ({','.join('?' for _ in phase_values)})")
                        params.extend(phase_values)
                    sql = (
                        f"SELECT rowid AS _fc_rowid, * FROM runs "
                        f"WHERE {' AND '.join(clauses)} "
                        "ORDER BY rowid DESC"
                    )
                    if limit is not None and len(clean_specs) <= chunk_size:
                        sql += " LIMIT ?"
                        params.append(int(limit))
                    rows = self._conn.execute(sql, params).fetchall()
                    for row in rows:
                        ordered_pairs.append((int(row["_fc_rowid"]), self._row_to_run(row)))
            if len(clean_specs) > chunk_size:
                ordered_pairs.sort(key=lambda pair: pair[0], reverse=True)
                if limit is not None:
                    ordered_pairs = ordered_pairs[: int(limit)]
            return [run for _, run in ordered_pairs]

        clauses = []
        params = []
        if spec_id is not None:
            clauses.append("spec_id = ?")
            params.append(spec_id.strip().upper())
        if phase_values:
            placeholders = ",".join("?" for _ in phase_values)
            clauses.append(f"phase IN ({placeholders})")
            params.extend(phase_values)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_clause = ""
        if limit is not None:
            limit_clause = " LIMIT ?"
            params.append(int(limit))
        sql = f"SELECT * FROM runs {where} ORDER BY rowid DESC{limit_clause}"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_run(row) for row in rows]

    def get_latest_run_for_spec(self, spec_id: str) -> RunRecord | None:
        """Return the most recent `RunRecord` for `spec_id`, or None."""
        runs = self.list_runs(spec_id=spec_id, limit=1)
        return runs[0] if runs else None

    def add_step(self, step: TimelineStep) -> TimelineStep:
        """Append an ordered timeline step to `run_id` atomically under `BEGIN IMMEDIATE`."""
        with self._write_tx():
            seq_row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM timeline_steps WHERE run_id = ?",
                (step.run_id,),
            ).fetchone()
            next_seq = int(seq_row["next_seq"]) if seq_row else 1
            self._conn.execute(
                """
                INSERT INTO timeline_steps (
                    id, run_id, seq, round_num, kind, status, summary,
                    duration_ms, output_excerpt, diff_excerpt,
                    lessons_injected_json, started_at, finished_at,
                    outcome_code, continuation_index, local_exit_code,
                    remote_checks_status, duration_measured
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    step.id,
                    step.run_id,
                    next_seq,
                    step.round_num,
                    step.kind.value,
                    step.status.value,
                    step.summary,
                    step.duration_ms,
                    step.output_excerpt,
                    step.diff_excerpt,
                    json.dumps(step.lessons_injected),
                    step.started_at,
                    step.finished_at,
                    step.outcome_code,
                    step.continuation_index,
                    step.local_exit_code,
                    step.remote_checks_status.value if step.remote_checks_status else None,
                    int(step.duration_measured),
                ),
            )
        return step.model_copy(update={"seq": next_seq})

    def update_step(self, step: TimelineStep) -> TimelineStep:
        """Update status, timing, structured outcomes, and excerpts of an existing step."""
        with self._write_tx():
            self._conn.execute(
                """
                UPDATE timeline_steps SET
                    status=?,
                    summary=?,
                    duration_ms=?,
                    output_excerpt=?,
                    diff_excerpt=?,
                    lessons_injected_json=?,
                    finished_at=?,
                    outcome_code=?,
                    continuation_index=?,
                    local_exit_code=?,
                    remote_checks_status=?,
                    duration_measured=?
                WHERE id=?
                """,
                (
                    step.status.value,
                    step.summary,
                    step.duration_ms,
                    step.output_excerpt,
                    step.diff_excerpt,
                    json.dumps(step.lessons_injected),
                    step.finished_at,
                    step.outcome_code,
                    step.continuation_index,
                    step.local_exit_code,
                    step.remote_checks_status.value if step.remote_checks_status else None,
                    int(step.duration_measured),
                    step.id,
                ),
            )
        return step

    def _fail_running_steps_in_tx(
        self,
        run_id: str,
        *,
        summary_suffix: str,
        outcome_code: str = StepOutcomeCode.INTERRUPTED_RECOVERY.value,
        finished_at: str | None = None,
    ) -> int:
        ts = finished_at or utc_now_iso()
        cursor = self._conn.execute(
            """
            UPDATE timeline_steps
            SET status = ?,
                summary = summary || ?,
                outcome_code = ?,
                duration_measured = 0,
                finished_at = ?
            WHERE run_id = ? AND status = ?
            """,
            (
                StepStatus.FAILED.value,
                summary_suffix,
                outcome_code,
                ts,
                run_id,
                StepStatus.RUNNING.value,
            ),
        )
        return int(cursor.rowcount)

    def fail_running_steps(
        self,
        run_id: str,
        *,
        summary_suffix: str,
        outcome_code: str = StepOutcomeCode.INTERRUPTED_RECOVERY.value,
        finished_at: str | None = None,
    ) -> int:
        """Atomically mark lingering `RUNNING` steps for `run_id` as terminal `FAILED`."""
        with self._write_tx():
            return self._fail_running_steps_in_tx(
                run_id,
                summary_suffix=summary_suffix,
                outcome_code=outcome_code,
                finished_at=finished_at,
            )

    @staticmethod
    def _row_to_step(row: sqlite3.Row) -> TimelineStep:
        keys = set(row.keys())
        raw_checks = row["remote_checks_status"] if "remote_checks_status" in keys else None
        remote_checks = (
            CheckStatus(raw_checks)
            if isinstance(raw_checks, str) and raw_checks in CheckStatus._value2member_map_
            else None
        )
        raw_dm = row["duration_measured"] if "duration_measured" in keys else None
        duration_measured = bool(raw_dm) if raw_dm is not None else False
        raw_cont = row["continuation_index"] if "continuation_index" in keys else None
        raw_exit = row["local_exit_code"] if "local_exit_code" in keys else None
        return TimelineStep(
            id=row["id"],
            run_id=row["run_id"],
            seq=int(row["seq"]) if "seq" in keys and row["seq"] is not None else 0,
            round_num=int(row["round_num"]),
            kind=StepKind(row["kind"]),
            status=StepStatus(row["status"]),
            summary=row["summary"],
            duration_ms=int(row["duration_ms"]),
            output_excerpt=(
                row["output_excerpt"]
                if "output_excerpt" in keys and row["output_excerpt"] is not None
                else ""
            ),
            diff_excerpt=(
                row["diff_excerpt"]
                if "diff_excerpt" in keys and row["diff_excerpt"] is not None
                else ""
            ),
            lessons_injected=(
                json.loads(row["lessons_injected_json"])
                if "lessons_injected_json" in keys and row["lessons_injected_json"]
                else []
            ),
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            outcome_code=row["outcome_code"] if "outcome_code" in keys else None,
            continuation_index=int(raw_cont) if raw_cont is not None else None,
            local_exit_code=int(raw_exit) if raw_exit is not None else None,
            remote_checks_status=remote_checks,
            duration_measured=duration_measured,
        )

    def list_steps(self, run_id: str) -> list[TimelineStep]:
        """List timeline steps for `run_id` in execution sequence order."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM timeline_steps WHERE run_id = ? ORDER BY seq ASC",
                (run_id,),
            ).fetchall()
        return [self._row_to_step(row) for row in rows]

    def list_all_steps(self) -> list[TimelineStep]:
        """List all timeline steps ordered by `(run_id, seq)` for Harness diagnostics."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM timeline_steps ORDER BY run_id ASC, seq ASC"
            ).fetchall()
        return [self._row_to_step(row) for row in rows]

    def list_steps_for_runs(
        self,
        run_ids: Sequence[str],
        *,
        statuses: Sequence[StepStatus] | None = None,
        kinds: Sequence[StepKind] | None = None,
        include_excerpts: bool = False,
        chunk_size: int = BULK_QUERY_CHUNK_SIZE,
    ) -> list[TimelineStep]:
        """Fetch projected timeline steps for scoped `run_ids` in bounded SQL chunks.

        Omits heavy `output_excerpt` and `diff_excerpt` columns by default and preserves
        pre-migration `mode=ro` safety without executing DDL or writes.
        """
        if chunk_size <= 0:
            raise ValueError(f"chunk_size must be positive, got {chunk_size}")
        clean_runs = _dedupe_non_empty(run_ids)
        if not clean_runs:
            return []

        status_values = list(dict.fromkeys(item.value for item in statuses)) if statuses else []
        kind_values = list(dict.fromkeys(item.value for item in kinds)) if kinds else []
        if statuses is not None and not status_values:
            return []
        if kinds is not None and not kind_values:
            return []

        requested_cols = (
            (*_PROJECTED_STEP_COLUMNS, *_PROJECTED_STEP_EXCERPT_COLUMNS)
            if include_excerpts
            else _PROJECTED_STEP_COLUMNS
        )
        steps: list[TimelineStep] = []
        with self._lock:
            existing_cols = self._table_columns("timeline_steps")
            selected_cols = [col for col in requested_cols if col in existing_cols]
            cols_sql = ", ".join(selected_cols)
            for idx in range(0, len(clean_runs), chunk_size):
                chunk = clean_runs[idx : idx + chunk_size]
                clauses = [f"run_id IN ({','.join('?' for _ in chunk)})"]
                params: list[Any] = list(chunk)
                if status_values:
                    clauses.append(f"status IN ({','.join('?' for _ in status_values)})")
                    params.extend(status_values)
                if kind_values:
                    clauses.append(f"kind IN ({','.join('?' for _ in kind_values)})")
                    params.extend(kind_values)
                sql = (
                    f"SELECT {cols_sql} FROM timeline_steps "
                    f"WHERE {' AND '.join(clauses)} "
                    "ORDER BY run_id ASC, seq ASC"
                )
                rows = self._conn.execute(sql, params).fetchall()
                steps.extend(self._row_to_step(row) for row in rows)

        if len(clean_runs) > chunk_size:
            steps.sort(key=lambda item: (item.run_id, item.seq))
        return steps

    def get_step_excerpts(
        self,
        step_ids: Sequence[str],
        *,
        max_chars: int = 400,
        include_diff: bool = False,
        chunk_size: int = BULK_QUERY_CHUNK_SIZE,
    ) -> dict[str, str]:
        """Targeted lookup fetching bounded, redacted excerpts ONLY for selected `step_ids`."""
        if chunk_size <= 0:
            raise ValueError(f"chunk_size must be positive, got {chunk_size}")
        clean_ids = _dedupe_non_empty(step_ids)
        if not clean_ids or max_chars <= 0:
            return {}

        cols_sql = "id, output_excerpt, diff_excerpt" if include_diff else "id, output_excerpt"
        excerpts: dict[str, str] = {}
        with self._lock:
            for idx in range(0, len(clean_ids), chunk_size):
                chunk = clean_ids[idx : idx + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT {cols_sql} FROM timeline_steps WHERE id IN ({placeholders})",
                    chunk,
                ).fetchall()
                for row in rows:
                    raw_out = str(row["output_excerpt"] or "")
                    if not raw_out.strip() and include_diff:
                        raw_out = str(row["diff_excerpt"] or "")
                    excerpts[str(row["id"])] = _bound_redacted_excerpt(raw_out, max_chars)
        return excerpts

    def _upsert_findings_in_tx(self, findings: Sequence[ReviewFinding]) -> None:
        if not findings:
            return
        self._conn.executemany(
            """
            INSERT OR REPLACE INTO review_findings (
                id, run_id, round_num, severity, category,
                file_path, line, title, detail,
                evidence_trace, spec_clause, origin_finding_id,
                original_severity, disposition, disposition_reason,
                delta, previous_severity
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    item.id,
                    item.run_id,
                    item.round_num,
                    item.severity.value,
                    item.category,
                    item.file_path,
                    item.line,
                    item.title,
                    item.detail,
                    item.evidence_trace,
                    item.spec_clause,
                    item.origin_finding_id,
                    item.original_severity.value if item.original_severity else None,
                    item.disposition.value,
                    item.disposition_reason,
                    item.delta.value if item.delta else None,
                    item.previous_severity.value if item.previous_severity else None,
                )
                for item in findings
            ],
        )

    def add_findings(self, findings: list[ReviewFinding]) -> None:
        """Persist a batch of `ReviewFinding` rows."""
        if not findings:
            return
        with self._write_tx():
            self._upsert_findings_in_tx(findings)

    def replace_round_findings(
        self,
        run_id: str,
        round_num: int,
        id_prefix: str,
        findings: list[ReviewFinding],
        *,
        updated_prior_findings: list[ReviewFinding] | None = None,
    ) -> None:
        """Atomically replace findings for `(run_id, round_num, id_prefix)` and upsert deltas.

        Deletes stale surplus rows matching `id LIKE '<escaped_id_prefix>%' ESCAPE '\\'` within
        the single `BEGIN IMMEDIATE` transaction before upserting delta-reannotated prior rows and
        the current round's findings.
        """
        like_pattern = f"{_escape_like_prefix(id_prefix)}%"
        with self._write_tx():
            self._conn.execute(
                "DELETE FROM review_findings "
                "WHERE run_id = ? AND round_num = ? AND id LIKE ? ESCAPE '\\'",
                (run_id, round_num, like_pattern),
            )
            to_upsert: list[ReviewFinding] = []
            if updated_prior_findings:
                to_upsert.extend(updated_prior_findings)
            to_upsert.extend(findings)
            self._upsert_findings_in_tx(to_upsert)

    @staticmethod
    def _row_to_finding(row: sqlite3.Row) -> ReviewFinding:
        keys = set(row.keys())
        raw_orig_severity = row["original_severity"] if "original_severity" in keys else None
        raw_disposition = row["disposition"] if "disposition" in keys else None
        if (
            isinstance(raw_disposition, str)
            and raw_disposition in FindingDisposition._value2member_map_
        ):
            disposition = FindingDisposition(raw_disposition)
        else:
            disposition = FindingDisposition.ACTIVE
        raw_delta = row["delta"] if "delta" in keys else None
        raw_prev_sev = row["previous_severity"] if "previous_severity" in keys else None
        return ReviewFinding(
            id=row["id"],
            run_id=row["run_id"],
            round_num=int(row["round_num"]),
            severity=FindingSeverity(row["severity"]),
            category=row["category"],
            file_path=row["file_path"] if "file_path" in keys else None,
            line=row["line"] if "line" in keys else None,
            title=row["title"],
            detail=row["detail"] if "detail" in keys and row["detail"] is not None else "",
            evidence_trace=(
                row["evidence_trace"]
                if "evidence_trace" in keys and row["evidence_trace"] is not None
                else ""
            ),
            spec_clause=row["spec_clause"] if "spec_clause" in keys else None,
            origin_finding_id=row["origin_finding_id"] if "origin_finding_id" in keys else None,
            original_severity=(FindingSeverity(raw_orig_severity) if raw_orig_severity else None),
            disposition=disposition,
            disposition_reason=(
                row["disposition_reason"]
                if "disposition_reason" in keys and row["disposition_reason"] is not None
                else ""
            ),
            delta=(
                FindingDelta(raw_delta)
                if isinstance(raw_delta, str) and raw_delta in FindingDelta._value2member_map_
                else None
            ),
            previous_severity=(FindingSeverity(raw_prev_sev) if raw_prev_sev else None),
        )

    def list_findings(self, run_id: str, *, round_num: int | None = None) -> list[ReviewFinding]:
        """List review findings for `run_id`, optionally filtered to one review round."""
        with self._lock:
            if round_num is None:
                rows = self._conn.execute(
                    "SELECT * FROM review_findings WHERE run_id = ? "
                    "ORDER BY round_num ASC, rowid ASC",
                    (run_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM review_findings WHERE run_id = ? AND round_num = ? "
                    "ORDER BY rowid ASC",
                    (run_id, round_num),
                ).fetchall()
        return [self._row_to_finding(row) for row in rows]

    def list_all_findings(self) -> list[ReviewFinding]:
        """List all review findings across all runs for Harness clustering."""
        with self._lock:
            rows = self._conn.execute("SELECT * FROM review_findings ORDER BY rowid ASC").fetchall()
        return [self._row_to_finding(row) for row in rows]

    def list_findings_for_runs(
        self,
        run_ids: Sequence[str],
        *,
        dispositions: Sequence[FindingDisposition] | None = None,
        severities: Sequence[FindingSeverity] | None = None,
        include_details: bool = False,
        chunk_size: int = BULK_QUERY_CHUNK_SIZE,
    ) -> list[ReviewFinding]:
        """Fetch projected review findings for scoped `run_ids` in bounded SQL chunks.

        Omits heavy `detail`, `evidence_trace`, and `disposition_reason` columns by default
        and preserves pre-migration `mode=ro` safety without executing DDL or writes.
        """
        if chunk_size <= 0:
            raise ValueError(f"chunk_size must be positive, got {chunk_size}")
        clean_runs = _dedupe_non_empty(run_ids)
        if not clean_runs:
            return []

        disp_values = (
            list(dict.fromkeys(item.value for item in dispositions)) if dispositions else []
        )
        sev_values = list(dict.fromkeys(item.value for item in severities)) if severities else []
        if dispositions is not None and not disp_values:
            return []
        if severities is not None and not sev_values:
            return []

        requested_cols = (
            (*_PROJECTED_FINDING_COLUMNS, *_PROJECTED_FINDING_DETAIL_COLUMNS)
            if include_details
            else _PROJECTED_FINDING_COLUMNS
        )
        ordered_pairs: list[tuple[int, ReviewFinding]] = []
        with self._lock:
            existing_cols = self._table_columns("review_findings")
            if (
                disp_values
                and "disposition" not in existing_cols
                and FindingDisposition.ACTIVE.value not in disp_values
            ):
                return []
            selected_cols = [col for col in requested_cols if col in existing_cols]
            cols_sql = ", ".join(["rowid AS _fc_rowid", *selected_cols])
            for idx in range(0, len(clean_runs), chunk_size):
                chunk = clean_runs[idx : idx + chunk_size]
                clauses = [f"run_id IN ({','.join('?' for _ in chunk)})"]
                params: list[Any] = list(chunk)
                if disp_values and "disposition" in existing_cols:
                    clauses.append(f"disposition IN ({','.join('?' for _ in disp_values)})")
                    params.extend(disp_values)
                if sev_values:
                    clauses.append(f"severity IN ({','.join('?' for _ in sev_values)})")
                    params.extend(sev_values)
                sql = (
                    f"SELECT {cols_sql} FROM review_findings "
                    f"WHERE {' AND '.join(clauses)} "
                    "ORDER BY rowid ASC"
                )
                rows = self._conn.execute(sql, params).fetchall()
                for row in rows:
                    ordered_pairs.append((int(row["_fc_rowid"]), self._row_to_finding(row)))

        if len(clean_runs) > chunk_size:
            ordered_pairs.sort(key=lambda pair: pair[0])
        return [finding for _, finding in ordered_pairs]

    def get_run_detail(self, run_id: str) -> RunDetail | None:
        """Load a `RunDetail` including all ordered steps and review findings."""
        run = self.get_run(run_id)
        if run is None:
            return None
        steps = self.list_steps(run_id)
        findings = self.list_findings(run_id)
        return RunDetail(
            **run.model_dump(),
            steps=steps,
            findings=findings,
        )

    # ------------------------------------------------------------------
    # Orthogonal Spec Controls (`spec_controls` table, v8)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_spec_controls(row: sqlite3.Row) -> SpecControls:
        return SpecControls(
            spec_id=str(row["spec_id"]),
            held=bool(row["held"]),
            hold_reason=row["hold_reason"],
            held_by=row["held_by"],
            forced_verify_profile=row["forced_verify_profile"],
            updated_at=str(row["updated_at"]),
        )

    def _get_spec_controls_in_lock(self, spec_id: str) -> SpecControls:
        normalized = spec_id.strip().upper()
        if not normalized:
            raise ValueError("spec_id cannot be empty")
        try:
            row = self._conn.execute(
                "SELECT * FROM spec_controls WHERE spec_id = ?",
                (normalized,),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return SpecControls(spec_id=normalized)
            raise
        if row is None:
            return SpecControls(spec_id=normalized)
        return self._row_to_spec_controls(row)

    def get_spec_controls(self, spec_id: str) -> SpecControls:
        """Read orthogonal `spec_controls` state (graceful default on pre-v8 `mode=ro` DBs)."""
        with self._lock:
            return self._get_spec_controls_in_lock(spec_id)

    def _clear_spec_hold_in_tx(self, spec_id: str, *, now: str | None = None) -> bool:
        """Clear `held`/`hold_reason`/`held_by` inside an active write tx preserving other cols."""
        normalized = spec_id.strip().upper()
        if not normalized:
            return False
        ts = now or utc_now_iso()
        cursor = self._conn.execute(
            """
            UPDATE spec_controls
            SET held = 0, hold_reason = NULL, held_by = NULL, updated_at = ?
            WHERE spec_id = ? AND held != 0
            """,
            (ts, normalized),
        )
        return int(cursor.rowcount) > 0

    def _check_merge_reservation(self, spec_id: str) -> None:
        latest = self.get_latest_run_for_spec(spec_id)
        if latest and latest.phase == RunPhase.MERGING:
            raise ValueError(f"Cannot change controls for {spec_id} while merging.")

    def apply_spec_hold(
        self,
        *,
        spec_id: str,
        held: bool,
        reason: str | None = None,
        actor: str | None = None,
        request_id: str | None = None,
        intent_id: int | None = None,
        run_id: str | None = None,
        supersede_pending: bool = False,
    ) -> tuple[SpecControls, ControlIntent | None, RuntimeEvent | None]:
        """Atomically apply HOLD/UNHOLD updating only hold columns and emitting `run.held`/`unheld`.

        - Preserves `forced_verify_profile` on conflict.
        - When `request_id` is supplied without `intent_id`, checks `(kind, spec_id, request_id)`
          inside `BEGIN IMMEDIATE` first and replays any existing intent idempotently.
        - When `intent_id` is supplied, transitions the `PENDING` intent to `APPLIED` in the same
          transaction.
        """
        normalized_spec_id = spec_id.strip().upper()
        if not normalized_spec_id:
            raise ValueError("spec_id cannot be empty")
        clean_request_id = self._normalize_optional_request_id(request_id)
        clean_actor = actor.strip() if isinstance(actor, str) and actor.strip() else None
        clean_reason: str | None = None
        if held:
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError("Hold reason cannot be empty or whitespace-only.")
            if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in reason.strip()):
                raise ValueError("Hold reason cannot contain control characters.")
            clean_reason = reason.strip()

        kind = ControlIntentKind.HOLD if held else ControlIntentKind.UNHOLD
        now = utc_now_iso()
        applied_intent: ControlIntent | None = None
        event: RuntimeEvent | None = None
        subscribers_snapshot: list[
            tuple[asyncio.AbstractEventLoop, asyncio.Queue[RuntimeEvent]]
        ] = []

        with self._write_tx():
            if intent_id is None and clean_request_id is not None:
                existing = self._conn.execute(
                    "SELECT * FROM control_intents WHERE kind = ? AND spec_id = ? "
                    "AND request_id = ?",
                    (kind.value, normalized_spec_id, clean_request_id),
                ).fetchone()
                if existing is not None:
                    return (
                        self._get_spec_controls_in_lock(normalized_spec_id),
                        self._row_to_intent(existing),
                        None,
                    )

            self._check_merge_reservation(normalized_spec_id)
            if intent_id is not None:
                upd = self._conn.execute(
                    """
                    UPDATE control_intents
                    SET status = ?, error = NULL, processed_at = ?
                    WHERE id = ? AND status = ? AND kind = ? AND spec_id = ?
                    """,
                    (
                        ControlIntentStatus.APPLIED.value,
                        now,
                        int(intent_id),
                        ControlIntentStatus.PENDING.value,
                        kind.value,
                        normalized_spec_id,
                    ),
                )
                if upd.rowcount != 1:
                    return self._get_spec_controls_in_lock(normalized_spec_id), None, None
                intent_row = self._conn.execute(
                    "SELECT * FROM control_intents WHERE id = ?",
                    (int(intent_id),),
                ).fetchone()
                if intent_row is not None:
                    applied_intent = self._row_to_intent(intent_row)
                    if clean_actor is None:
                        clean_actor = applied_intent.actor
                    if clean_request_id is None:
                        clean_request_id = applied_intent.request_id

            if supersede_pending:
                self._conn.execute(
                    """
                    UPDATE control_intents
                    SET status = ?, error = ?, processed_at = ?
                    WHERE spec_id = ?
                      AND status = ?
                      AND kind IN (?, ?)
                      AND (? IS NULL OR id < ?)
                    """,
                    (
                        ControlIntentStatus.FAILED.value,
                        "superseded_by_direct_control: Superseded by direct hold/unhold.",
                        now,
                        normalized_spec_id,
                        ControlIntentStatus.PENDING.value,
                        ControlIntentKind.HOLD.value,
                        ControlIntentKind.UNHOLD.value,
                        int(intent_id) if intent_id is not None else None,
                        int(intent_id) if intent_id is not None else None,
                    ),
                )

            self._conn.execute(
                """
                INSERT INTO spec_controls (
                    spec_id, held, hold_reason, held_by, forced_verify_profile, updated_at
                ) VALUES (?, ?, ?, ?, NULL, ?)
                ON CONFLICT(spec_id) DO UPDATE SET
                    held = excluded.held,
                    hold_reason = excluded.hold_reason,
                    held_by = excluded.held_by,
                    updated_at = excluded.updated_at
                """,
                (
                    normalized_spec_id,
                    1 if held else 0,
                    clean_reason if held else None,
                    clean_actor if held else None,
                    now,
                ),
            )

            if intent_id is None and clean_request_id is not None:
                direct_payload: dict[str, Any] = {}
                if clean_reason is not None:
                    direct_payload["reason"] = clean_reason
                cursor = self._conn.execute(
                    """
                    INSERT INTO control_intents (
                        kind, spec_id, payload_json, status, error, created_at, processed_at,
                        request_id, actor
                    ) VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?)
                    """,
                    (
                        kind.value,
                        normalized_spec_id,
                        json.dumps(direct_payload),
                        ControlIntentStatus.APPLIED.value,
                        now,
                        now,
                        clean_request_id,
                        clean_actor,
                    ),
                )
                applied_intent = ControlIntent(
                    id=int(cursor.lastrowid or 0),
                    kind=kind,
                    spec_id=normalized_spec_id,
                    payload=direct_payload,
                    status=ControlIntentStatus.APPLIED,
                    error=None,
                    created_at=now,
                    processed_at=now,
                    request_id=clean_request_id,
                    actor=clean_actor,
                )

            controls = self._get_spec_controls_in_lock(normalized_spec_id)
            event_type = "run.held" if held else "run.unheld"
            event_msg = (
                f"Placed hold on {normalized_spec_id}: {redact_text(clean_reason or '')}"
                if held
                else f"Cleared hold on {normalized_spec_id}."
            )
            event_payload: dict[str, Any] = {
                "held": held,
                "reason": redact_text(clean_reason) if clean_reason is not None else None,
                "actor": clean_actor,
                "request_id": clean_request_id,
            }
            if applied_intent is not None:
                event_payload["intent_id"] = applied_intent.id
            event = self._insert_event(
                event_type,
                event_msg,
                normalized_spec_id,
                run_id,
                event_payload,
            )
            subscribers_snapshot = list(self._subscribers)

        if event is not None:
            self._broadcast_event(subscribers_snapshot, event)
        return controls, applied_intent, event

    def apply_spec_verify_profile(
        self,
        *,
        spec_id: str,
        profile_name: str,
        validator: Callable[[str | None], tuple[str | None, int, int, bool]],
        actor: str | None = None,
        request_id: str | None = None,
        intent_id: int | None = None,
        run_id: str | None = None,
        supersede_pending: bool = False,
        pending_rank_resolver: Callable[[str], int | None] | None = None,
    ) -> tuple[SpecControls, ControlIntent | None, RuntimeEvent | None, bool]:
        """Atomically persist `forced_verify_profile` and emit `run.verify_profile_escalated`.

        - Runs `validator(current_forced_profile)` inside `BEGIN IMMEDIATE` so concurrent
          escalations cannot race or downgrade.
        - Preserves `held`, `hold_reason`, and `held_by` on conflict.
        - When `changed=False` (idempotent same-name no-op), settles `intent_id`/`request_id`
          as `APPLIED` without mutating `spec_controls` or emitting a duplicate event.
        """
        normalized_spec_id = spec_id.strip().upper()
        if not normalized_spec_id:
            raise ValueError("spec_id cannot be empty")
        if not isinstance(profile_name, str) or not profile_name.strip():
            raise ValueError("Verify profile name cannot be empty or whitespace-only.")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in profile_name):
            raise ValueError("Verify profile name cannot contain control characters.")
        clean_profile = profile_name.strip()
        clean_request_id = self._normalize_optional_request_id(request_id)
        clean_actor = actor.strip() if isinstance(actor, str) and actor.strip() else None

        kind = ControlIntentKind.SET_VERIFY_PROFILE
        now = utc_now_iso()
        applied_intent: ControlIntent | None = None
        event: RuntimeEvent | None = None
        changed = False
        subscribers_snapshot: list[
            tuple[asyncio.AbstractEventLoop, asyncio.Queue[RuntimeEvent]]
        ] = []

        with self._write_tx():
            if intent_id is None and clean_request_id is not None:
                existing = self._conn.execute(
                    "SELECT * FROM control_intents WHERE kind = ? AND spec_id = ? "
                    "AND request_id = ?",
                    (kind.value, normalized_spec_id, clean_request_id),
                ).fetchone()
                if existing is not None:
                    return (
                        self._get_spec_controls_in_lock(normalized_spec_id),
                        self._row_to_intent(existing),
                        None,
                        False,
                    )

            current_controls = self._get_spec_controls_in_lock(normalized_spec_id)
            prev_profile, prev_rank, target_rank, changed = validator(
                current_controls.forced_verify_profile
            )

            self._check_merge_reservation(normalized_spec_id)
            if intent_id is not None:
                upd = self._conn.execute(
                    """
                    UPDATE control_intents
                    SET status = ?, error = NULL, processed_at = ?
                    WHERE id = ? AND status = ? AND kind = ? AND spec_id = ?
                    """,
                    (
                        ControlIntentStatus.APPLIED.value,
                        now,
                        int(intent_id),
                        ControlIntentStatus.PENDING.value,
                        kind.value,
                        normalized_spec_id,
                    ),
                )
                if upd.rowcount != 1:
                    return current_controls, None, None, False
                intent_row = self._conn.execute(
                    "SELECT * FROM control_intents WHERE id = ?",
                    (int(intent_id),),
                ).fetchone()
                if intent_row is not None:
                    applied_intent = self._row_to_intent(intent_row)
                    if clean_actor is None:
                        clean_actor = applied_intent.actor
                    if clean_request_id is None:
                        clean_request_id = applied_intent.request_id

            if supersede_pending:
                pending_rows = self._conn.execute(
                    """
                    SELECT id, payload_json FROM control_intents
                    WHERE spec_id = ?
                      AND status = ?
                      AND kind = ?
                      AND (? IS NULL OR id < ?)
                    """,
                    (
                        normalized_spec_id,
                        ControlIntentStatus.PENDING.value,
                        kind.value,
                        int(intent_id) if intent_id is not None else None,
                        int(intent_id) if intent_id is not None else None,
                    ),
                ).fetchall()
                ids_to_supersede: list[int] = []
                for prow in pending_rows:
                    keep_pending = False
                    if pending_rank_resolver is not None:
                        try:
                            p_payload = json.loads(prow["payload_json"] or "{}")
                        except ValueError:
                            p_payload = {}
                        raw_p = p_payload.get("profile") if isinstance(p_payload, dict) else None
                        if (
                            isinstance(raw_p, str)
                            and raw_p.strip()
                            and not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_p)
                        ):
                            p_rank = pending_rank_resolver(raw_p.strip())
                            if p_rank is not None and p_rank > target_rank:
                                keep_pending = True
                    if not keep_pending:
                        ids_to_supersede.append(int(prow["id"]))
                if ids_to_supersede:
                    placeholders = ",".join("?" for _ in ids_to_supersede)
                    self._conn.execute(
                        f"""
                        UPDATE control_intents
                        SET status = ?, error = ?, processed_at = ?
                        WHERE id IN ({placeholders})
                        """,
                        (
                            ControlIntentStatus.FAILED.value,
                            (
                                "superseded_by_direct_control: "
                                "Superseded by direct set-verify-profile."
                            ),
                            now,
                            *ids_to_supersede,
                        ),
                    )

            if changed:
                self._conn.execute(
                    """
                    INSERT INTO spec_controls (
                        spec_id, held, hold_reason, held_by, forced_verify_profile, updated_at
                    ) VALUES (?, 0, NULL, NULL, ?, ?)
                    ON CONFLICT(spec_id) DO UPDATE SET
                        forced_verify_profile = excluded.forced_verify_profile,
                        updated_at = excluded.updated_at
                    """,
                    (
                        normalized_spec_id,
                        clean_profile,
                        now,
                    ),
                )

            if intent_id is None and clean_request_id is not None:
                direct_payload: dict[str, Any] = {"profile": clean_profile}
                cursor = self._conn.execute(
                    """
                    INSERT INTO control_intents (
                        kind, spec_id, payload_json, status, error, created_at, processed_at,
                        request_id, actor
                    ) VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?)
                    """,
                    (
                        kind.value,
                        normalized_spec_id,
                        json.dumps(direct_payload),
                        ControlIntentStatus.APPLIED.value,
                        now,
                        now,
                        clean_request_id,
                        clean_actor,
                    ),
                )
                applied_intent = ControlIntent(
                    id=int(cursor.lastrowid or 0),
                    kind=kind,
                    spec_id=normalized_spec_id,
                    payload=direct_payload,
                    status=ControlIntentStatus.APPLIED,
                    error=None,
                    created_at=now,
                    processed_at=now,
                    request_id=clean_request_id,
                    actor=clean_actor,
                )

            controls = self._get_spec_controls_in_lock(normalized_spec_id)
            if changed:
                event_payload: dict[str, Any] = {
                    "previous_profile": prev_profile,
                    "profile": clean_profile,
                    "forced_verify_profile": clean_profile,
                    "previous_rank": prev_rank,
                    "rank": target_rank,
                    "actor": clean_actor,
                    "request_id": clean_request_id,
                }
                if applied_intent is not None:
                    event_payload["intent_id"] = applied_intent.id
                event = self._insert_event(
                    "run.verify_profile_escalated",
                    (
                        f"Escalated verify profile for {normalized_spec_id} to "
                        f"{clean_profile!r} (rank {prev_rank} -> {target_rank})."
                    ),
                    normalized_spec_id,
                    run_id,
                    event_payload,
                )
                subscribers_snapshot = list(self._subscribers)

        if event is not None:
            self._broadcast_event(subscribers_snapshot, event)
        return controls, applied_intent, event, changed

    # ------------------------------------------------------------------
    # Control Intents (CLI -> Daemon Safe Mutation Queue)
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_optional_request_id(request_id: str | None) -> str | None:
        if request_id is None:
            return None
        if not isinstance(request_id, str):
            raise ValueError("request_id must be a string.")
        cleaned = request_id.strip()
        if not cleaned:
            raise ValueError("request_id cannot be empty or whitespace-only.")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
            raise ValueError("request_id cannot contain control characters.")
        return cleaned

    @staticmethod
    def _row_to_intent(row: sqlite3.Row) -> ControlIntent:
        keys = set(row.keys())
        return ControlIntent(
            id=int(row["id"]),
            kind=ControlIntentKind(row["kind"]),
            spec_id=str(row["spec_id"]),
            payload=json.loads(row["payload_json"] or "{}"),
            status=ControlIntentStatus(row["status"]),
            error=row["error"],
            created_at=str(row["created_at"]),
            processed_at=row["processed_at"],
            request_id=row["request_id"] if "request_id" in keys else None,
            actor=row["actor"] if "actor" in keys else None,
        )

    def find_intent_by_request_id_immediate(
        self,
        kind: ControlIntentKind,
        spec_id: str,
        request_id: str,
    ) -> ControlIntent | None:
        """Check `(kind, spec_id, request_id)` inside `BEGIN IMMEDIATE` before live checks."""
        normalized_spec_id = spec_id.strip().upper()
        if not normalized_spec_id:
            raise ValueError("spec_id cannot be empty")
        clean_request_id = self._normalize_optional_request_id(request_id)
        if clean_request_id is None:
            return None
        with self._write_tx():
            row = self._conn.execute(
                "SELECT * FROM control_intents WHERE kind = ? AND spec_id = ? AND request_id = ?",
                (kind.value, normalized_spec_id, clean_request_id),
            ).fetchone()
        return self._row_to_intent(row) if row is not None else None

    def get_intent_by_request_id(
        self,
        kind: ControlIntentKind,
        spec_id: str,
        request_id: str,
    ) -> ControlIntent | None:
        """Read-only lookup for `(kind, spec_id, request_id)` (graceful None on pre-v8 DBs)."""
        normalized_spec_id = spec_id.strip().upper()
        clean_request_id = self._normalize_optional_request_id(request_id)
        if not normalized_spec_id or clean_request_id is None:
            return None
        with self._lock:
            try:
                row = self._conn.execute(
                    "SELECT * FROM control_intents WHERE kind = ? AND spec_id = ? "
                    "AND request_id = ?",
                    (kind.value, normalized_spec_id, clean_request_id),
                ).fetchone()
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if "no such table" in msg or "no such column" in msg:
                    return None
                raise
        return self._row_to_intent(row) if row is not None else None

    def has_pending_control_intent(
        self,
        spec_id: str,
        kinds: Sequence[ControlIntentKind],
    ) -> bool:
        """Return True iff at least one `PENDING` control intent matches `(spec_id, kinds)`."""
        normalized_spec_id = spec_id.strip().upper()
        kind_values = list(dict.fromkeys(k.value for k in kinds))
        if not normalized_spec_id or not kind_values:
            return False
        placeholders = ",".join("?" for _ in kind_values)
        with self._lock:
            try:
                row = self._conn.execute(
                    f"SELECT 1 FROM control_intents "
                    f"WHERE spec_id = ? AND status = ? AND kind IN ({placeholders}) LIMIT 1",
                    (normalized_spec_id, ControlIntentStatus.PENDING.value, *kind_values),
                ).fetchone()
            except sqlite3.OperationalError as exc:
                if self.read_only and "no such table" in str(exc).lower():
                    return False
                raise
        return row is not None

    def enqueue_intent(
        self,
        *,
        kind: ControlIntentKind,
        spec_id: str,
        payload: dict[str, Any] | None = None,
        project_id: str | None = None,
        expected_run_id: str | None = None,
        head_sha: str | None = None,
        requester: str | None = None,
        expires_at: str | None = None,
        dedupe_key: str | None = None,
        request_id: str | None = None,
        actor: str | None = None,
    ) -> ControlIntent:
        """Persist a new `PENDING` intent under `BEGIN IMMEDIATE` (idempotent on `request_id`)."""
        normalized_spec_id = spec_id.strip().upper()
        if not normalized_spec_id:
            raise ValueError("spec_id cannot be empty")
        clean_request_id = self._normalize_optional_request_id(request_id)
        clean_actor = actor.strip() if isinstance(actor, str) and actor.strip() else None
        clean_payload = dict(payload or {})
        for key, val in (
            ("project_id", project_id),
            ("expected_run_id", expected_run_id),
            ("head_sha", head_sha),
            ("requester", requester),
            ("expires_at", expires_at),
            ("dedupe_key", dedupe_key),
        ):
            if val is not None:
                clean_payload[key] = val
        created_at = utc_now_iso()
        with self._write_tx():
            if clean_request_id is not None:
                existing = self._conn.execute(
                    "SELECT * FROM control_intents WHERE kind = ? AND spec_id = ? "
                    "AND request_id = ?",
                    (kind.value, normalized_spec_id, clean_request_id),
                ).fetchone()
                if existing is not None:
                    return self._row_to_intent(existing)
            cursor = self._conn.execute(
                """
                INSERT INTO control_intents (
                    kind, spec_id, payload_json, status, created_at, request_id, actor
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    kind.value,
                    normalized_spec_id,
                    json.dumps(clean_payload),
                    ControlIntentStatus.PENDING.value,
                    created_at,
                    clean_request_id,
                    clean_actor,
                ),
            )
            intent_id = int(cursor.lastrowid or 0)
        return ControlIntent(
            id=intent_id,
            kind=kind,
            spec_id=normalized_spec_id,
            payload=clean_payload,
            status=ControlIntentStatus.PENDING,
            error=None,
            created_at=created_at,
            processed_at=None,
            request_id=clean_request_id,
            actor=clean_actor,
        )

    def get_intent(self, intent_id: int) -> ControlIntent | None:
        """Return a single `ControlIntent` by ID, or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM control_intents WHERE id = ?",
                (intent_id,),
            ).fetchone()
        return self._row_to_intent(row) if row else None

    def list_pending_intents(self, *, limit: int | None = 100) -> list[ControlIntent]:
        """List pending control intents in FIFO insertion order, optionally across all pages."""
        if limit is not None and limit <= 0:
            return []
        with self._lock:
            if (
                self.read_only
                and not self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='control_intents'"
                ).fetchone()
            ):
                return []  # Pre-v2 inspection must not migrate the database.
            cursor = self._conn.execute(
                "SELECT * FROM control_intents WHERE status = ? ORDER BY id ASC LIMIT ?",
                (ControlIntentStatus.PENDING.value, -1 if limit is None else int(limit)),
            )
            pending = []
            while rows := cursor.fetchmany(100):
                for row in rows:
                    try:
                        pending.append(self._row_to_intent(row))
                    except (ValueError, TypeError) as exc:
                        if not self.read_only:
                            # Never deserialize the malformed payload again during completion.
                            with self._write_tx():
                                self._conn.execute(
                                    "UPDATE control_intents SET status=?, error=?, processed_at=? "
                                    "WHERE id=? AND status=?",
                                    (
                                        ControlIntentStatus.FAILED.value,
                                        f"Malformed control intent ({type(exc).__name__})",
                                        utc_now_iso(),
                                        row["id"],
                                        ControlIntentStatus.PENDING.value,
                                    ),
                                )
        return pending

    def complete_intent(
        self,
        intent_id: int,
        *,
        status: ControlIntentStatus = ControlIntentStatus.APPLIED,
        error: str | None = None,
    ) -> ControlIntent | None:
        """Atomically transition a `PENDING` intent to `APPLIED` or `FAILED`."""
        if status not in {ControlIntentStatus.APPLIED, ControlIntentStatus.FAILED}:
            raise ValueError(f"Terminal intent status must be applied or failed, got {status!r}")
        processed_at = utc_now_iso()
        with self._write_tx():
            cursor = self._conn.execute(
                """
                UPDATE control_intents
                SET status = ?, error = ?, processed_at = ?
                WHERE id = ? AND status = ?
                """,
                (status.value, error, processed_at, intent_id, ControlIntentStatus.PENDING.value),
            )
            if cursor.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM control_intents WHERE id = ?",
                (intent_id,),
            ).fetchone()
        return self._row_to_intent(row) if row else None

    # ------------------------------------------------------------------
    # Research Attempts, Prelaunch Finalization & Budget Ledger (v9)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_research_attempt(row: sqlite3.Row) -> ResearchAttemptRecord:
        return ResearchAttemptRecord(
            attempt_id=str(row["attempt_id"]),
            project_id=str(row["project_id"]),
            spec_id=str(row["spec_id"]),
            run_id=str(row["run_id"]),
            epoch=int(row["epoch"]),
            spec_sha=str(row["spec_sha"]),
            base_oid=str(row["base_oid"]),
            policy_sha=str(row["policy_sha"]),
            request_sha=row["request_sha"],
            backend=str(row["backend"]),
            job_handle=row["job_handle"],
            substate=str(row["substate"]),
            lease_until=row["lease_until"],
            lease_generation=int(row["lease_generation"])
            if "lease_generation" in set(row.keys())
            else 0,
            last_seq=int(row["last_seq"]),
            deadline_at=row["deadline_at"],
            bundle_sha=row["bundle_sha"],
            audit_sha=row["audit_sha"],
            auditor_report_sha=row["auditor_report_sha"],
            skeptic_report_sha=row["skeptic_report_sha"],
            verdict_json=row["verdict_json"],
            active_revision=int(row["active_revision"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def _outstanding_research_budget_in_tx(
        self, *, project_id: str | None = None
    ) -> dict[str, int]:
        """Compute aggregate outstanding reserved/unknown budget inside an active transaction."""
        dims = (
            "wall_seconds",
            "cpu_seconds",
            "gpu_seconds",
            "tokens",
            "trials",
            "parallelism",
            "output_bytes",
        )
        totals = {d: 0 for d in dims}
        if project_id is not None:
            rows = self._conn.execute(
                """
                SELECT l.allocation_id, l.attempt_id, l.entry_kind,
                       l.wall_seconds, l.cpu_seconds, l.gpu_seconds,
                       l.tokens, l.trials, l.parallelism, l.output_bytes
                FROM research_budget_ledger AS l
                JOIN research_attempts AS a ON a.attempt_id = l.attempt_id
                WHERE a.project_id = ?
                """,
                (project_id.strip(),),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT allocation_id, attempt_id, entry_kind,
                       wall_seconds, cpu_seconds, gpu_seconds,
                       tokens, trials, parallelism, output_bytes
                FROM research_budget_ledger
                """
            ).fetchall()

        closed_allocs: set[str] = set()
        reserve_rows: dict[str, sqlite3.Row] = {}
        for row in rows:
            alloc_id = str(row["allocation_id"])
            kind = str(row["entry_kind"])
            if kind in {"settle", "release"}:
                closed_allocs.add(alloc_id)
            elif kind == "reserve" and alloc_id not in reserve_rows:
                reserve_rows[alloc_id] = row

        peak_parallel_by_attempt: dict[str, int] = {}
        for alloc_id, row in reserve_rows.items():
            if alloc_id in closed_allocs:
                continue
            for dim in (
                "wall_seconds",
                "cpu_seconds",
                "gpu_seconds",
                "tokens",
                "trials",
                "output_bytes",
            ):
                totals[dim] += int(row[dim])
            att_id = str(row["attempt_id"])
            peak_parallel_by_attempt[att_id] = max(
                peak_parallel_by_attempt.get(att_id, 0), int(row["parallelism"])
            )
        totals["parallelism"] = sum(peak_parallel_by_attempt.values())
        return totals

    def get_outstanding_research_budget(self, *, project_id: str | None = None) -> dict[str, int]:
        """Return aggregate outstanding reserved/unknown budget (graceful zeros on pre-v9 DBs)."""
        with self._lock:
            try:
                return self._outstanding_research_budget_in_tx(project_id=project_id)
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return {
                        "wall_seconds": 0,
                        "cpu_seconds": 0,
                        "gpu_seconds": 0,
                        "tokens": 0,
                        "trials": 0,
                        "parallelism": 0,
                        "output_bytes": 0,
                    }
                raise

    def claim_research_attempt(
        self,
        *,
        project_id: str,
        spec_id: str,
        spec_sha: str,
        base_oid: str,
        policy_sha: str,
        backend: str,
        budget: ResearchBudget,
        branch_name: str,
        target_branch: str,
        executor_host: str | None = None,
        deadline_at: str | None = None,
        lease_ttl_sec: float | int = DEFAULT_RUN_LEASE_TTL_SEC,
        lease_owner_pid: int | None = None,
        search_budget: ResearchBudget | None = None,
        replay_budget: ResearchBudget | None = None,
        aggregate_ceiling: ResearchBudget | None = None,
    ) -> tuple[RunRecord, ResearchAttemptRecord] | None:
        """Atomically reserve `(run_id, attempt_id, epoch)` in `staging` with initial budget.

        - Allocates a new `RunRecord` in `RunPhase.RESEARCHING`.
        - Inserts `research_attempts` with `substate='staging'` and `request_sha=NULL`
          (distinguishing proven never-launched claims from `launching`/`executing`).
        - Records initial idempotent budget reservation(s) in `research_budget_ledger`
          (split into search + replay allocations when both are provided) after checking
          optional `aggregate_ceiling` atomically under `BEGIN IMMEDIATE`.
        - Enforces at most one live non-terminal attempt per `(project_id, spec_id)` and
          refuses to supersede active runs, unresolved human gates or completed deliveries.
        """
        normalized_project_id = project_id.strip()
        normalized_spec_id = spec_id.strip().upper()
        if not normalized_project_id:
            raise ValueError("project_id cannot be empty")
        if not normalized_spec_id:
            raise ValueError("spec_id cannot be empty")
        backend = backend.strip()
        if not KEY_RE.fullmatch(backend):
            raise ValueError("Invalid research backend")
        if not DIGEST_RE.fullmatch(spec_sha):
            raise ValueError("Invalid research spec_sha (expected 64-hex)")
        if not DIGEST_RE.fullmatch(policy_sha):
            raise ValueError("Invalid research policy_sha (expected 64-hex)")
        if not GIT_OID_RE.fullmatch(base_oid):
            raise ValueError("Invalid research base_oid (expected 40- or 64-hex)")

        now_dt = datetime.now(UTC)
        now = _format_utc_iso(now_dt)
        owner_pid = os.getpid() if lease_owner_pid is None else lease_owner_pid
        lease_until = _format_utc_iso(now_dt + timedelta(seconds=float(lease_ttl_sec)))

        with self._write_tx():
            latest_run_row = self._conn.execute(
                """
                SELECT phase
                FROM runs
                WHERE spec_id = ?
                ORDER BY rowid DESC
                LIMIT 1
                """,
                (normalized_spec_id,),
            ).fetchone()
            if latest_run_row is not None:
                latest_phase = RunPhase(latest_run_row["phase"])
                if (
                    latest_phase
                    in {RunPhase.MERGED, RunPhase.RESEARCH_CLOSED, RunPhase.NEEDS_HUMAN}
                    or latest_phase.is_transient
                ):
                    return None

            existing_live = self._conn.execute(
                """
                SELECT 1
                FROM research_attempts
                WHERE project_id = ?
                  AND spec_id = ?
                  AND substate NOT IN ('decided', 'cancelled', 'failed', 'closed')
                LIMIT 1
                """,
                (normalized_project_id, normalized_spec_id),
            ).fetchone()
            if existing_live is not None:
                return None

            if aggregate_ceiling is not None:
                outstanding = self._outstanding_research_budget_in_tx(
                    project_id=normalized_project_id
                )
                for dim in (
                    "wall_seconds",
                    "cpu_seconds",
                    "gpu_seconds",
                    "tokens",
                    "trials",
                    "parallelism",
                    "output_bytes",
                ):
                    req_val = int(getattr(budget, dim))
                    max_val = int(getattr(aggregate_ceiling, dim))
                    if req_val > 0 and outstanding[dim] + req_val > max_val:
                        raise ResearchBudgetCapacityError(
                            f"Aggregate research budget ceiling exceeded for {dim!r}: "
                            f"outstanding={outstanding[dim]} + requested={req_val} > "
                            f"ceiling={max_val}."
                        )

            epoch_row = self._conn.execute(
                """
                SELECT COALESCE(MAX(epoch), 0) AS max_epoch
                FROM research_attempts
                WHERE project_id = ? AND spec_id = ?
                """,
                (normalized_project_id, normalized_spec_id),
            ).fetchone()
            epoch = int(epoch_row["max_epoch"]) + 1 if epoch_row is not None else 1

            run_id = self._allocate_run_id_in_tx()
            attempt_id = f"att-{run_id}-e{epoch}"

            run = RunRecord(
                id=run_id,
                spec_id=normalized_spec_id,
                phase=RunPhase.RESEARCHING,
                stage=RunStage.FULL,
                branch_name=branch_name,
                target_branch=target_branch,
                base_sha=base_oid,
                max_autofix_rounds=0,
                executor_host=executor_host,
                lease_expires_at=lease_until,
                lease_owner_pid=owner_pid,
                started_at=now,
                updated_at=now,
            )
            self._insert_run_row(run)

            self._conn.execute(
                """
                INSERT INTO research_attempts (
                    attempt_id, project_id, spec_id, run_id, epoch,
                    spec_sha, base_oid, policy_sha, request_sha,
                    backend, job_handle, substate, lease_until,
                    last_seq, deadline_at, active_revision,
                    created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, 'staging', ?, 0, ?, 0, ?, ?
                )
                """,
                (
                    attempt_id,
                    normalized_project_id,
                    normalized_spec_id,
                    run_id,
                    epoch,
                    spec_sha,
                    base_oid,
                    policy_sha,
                    backend,
                    lease_until,
                    deadline_at,
                    now,
                    now,
                ),
            )

            reservations: tuple[tuple[str, str, ResearchBudget], ...]
            if search_budget is not None and replay_budget is not None:
                reservations = (
                    (f"alloc:{attempt_id}:search", "search", search_budget),
                    (f"alloc:{attempt_id}:replay", "replay", replay_budget),
                )
            else:
                reservations = ((f"alloc:{attempt_id}", "staging", budget),)

            for alloc_id, phase_label, res_budget in reservations:
                self._conn.execute(
                    """
                    INSERT INTO research_budget_ledger (
                        allocation_id, settlement_id, attempt_id, phase, entry_kind,
                        wall_seconds, cpu_seconds, gpu_seconds, tokens, trials,
                        parallelism, output_bytes, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        alloc_id,
                        "reserve:0",
                        attempt_id,
                        phase_label,
                        "reserve",
                        res_budget.wall_seconds,
                        res_budget.cpu_seconds,
                        res_budget.gpu_seconds,
                        res_budget.tokens,
                        res_budget.trials,
                        res_budget.parallelism,
                        res_budget.output_bytes,
                        now,
                    ),
                )

            attempt_row = self._conn.execute(
                "SELECT * FROM research_attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            assert attempt_row is not None
            return run, self._row_to_research_attempt(attempt_row)

    def finalize_research_prelaunch(
        self,
        attempt_id: str,
        epoch: int,
        *,
        request_sha: str,
        job_handle: str | None = None,
    ) -> ResearchAttemptRecord | None:
        """Fenced CAS moving `staging` -> `launching` with immutable `request_sha`."""
        clean_sha = request_sha.strip()
        if not DIGEST_RE.fullmatch(clean_sha):
            raise ValueError(f"Invalid research request_sha (expected 64-hex): {request_sha!r}")
        now = utc_now_iso()
        with self._write_tx():
            cursor = self._conn.execute(
                """
                UPDATE research_attempts
                SET request_sha = ?,
                    job_handle = COALESCE(?, job_handle),
                    substate = 'launching',
                    updated_at = ?
                WHERE attempt_id = ?
                  AND epoch = ?
                  AND substate = 'staging'
                  AND request_sha IS NULL
                """,
                (clean_sha, job_handle, now, attempt_id, int(epoch)),
            )
            if cursor.rowcount != 1:
                return None
            row = self._conn.execute(
                "SELECT * FROM research_attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            return self._row_to_research_attempt(row) if row is not None else None

    def get_research_attempt(self, attempt_id: str) -> ResearchAttemptRecord | None:
        """Fetch a `ResearchAttemptRecord` by ID (graceful None on pre-v9 `mode=ro` DBs)."""
        with self._lock:
            try:
                row = self._conn.execute(
                    "SELECT * FROM research_attempts WHERE attempt_id = ?",
                    (attempt_id,),
                ).fetchone()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return None
                raise
        return self._row_to_research_attempt(row) if row is not None else None

    def get_active_research_attempt(
        self, project_id: str, spec_id: str
    ) -> ResearchAttemptRecord | None:
        """Fetch the active non-terminal research attempt for `(project_id, spec_id)`, if any."""
        with self._lock:
            try:
                row = self._conn.execute(
                    """
                    SELECT *
                    FROM research_attempts
                    WHERE project_id = ?
                      AND spec_id = ?
                      AND substate NOT IN ('decided', 'cancelled', 'failed', 'closed')
                    LIMIT 1
                    """,
                    (project_id.strip(), spec_id.strip().upper()),
                ).fetchone()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return None
                raise
        return self._row_to_research_attempt(row) if row is not None else None

    def list_research_run_ids(self, *, spec_id: str | None = None) -> set[str]:
        """Identify research runs across all phases within this project's runtime DB."""
        sql = "SELECT run_id FROM research_attempts"
        params: tuple[str, ...] = ()
        if spec_id is not None:
            sql += " WHERE spec_id = ?"
            params = (spec_id.strip().upper(),)
        with self._lock:
            try:
                return {str(row["run_id"]) for row in self._conn.execute(sql, params)}
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return set()
                raise

    def list_research_attempts(
        self, *, project_id: str | None = None, spec_id: str | None = None
    ) -> list[ResearchAttemptRecord]:
        """List research attempts (graceful empty list on pre-v9 `mode=ro` DBs)."""
        clauses: list[str] = []
        params: list[Any] = []
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(project_id.strip())
        if spec_id is not None:
            clauses.append("spec_id = ?")
            params.append(spec_id.strip().upper())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            try:
                rows = self._conn.execute(
                    f"SELECT * FROM research_attempts {where} ORDER BY created_at DESC, epoch DESC",
                    params,
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return []
                raise
        return [self._row_to_research_attempt(row) for row in rows]

    def list_research_budget_entries(self, attempt_id: str) -> list[dict[str, Any]]:
        """List budget ledger entries for `attempt_id` (graceful empty list on pre-v9 DBs)."""
        with self._lock:
            try:
                rows = self._conn.execute(
                    """
                    SELECT * FROM research_budget_ledger
                    WHERE attempt_id = ?
                    ORDER BY recorded_at ASC, allocation_id ASC, settlement_id ASC
                    """,
                    (attempt_id,),
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return []
                raise
        return [dict(row) for row in rows]

    def record_research_budget_settlement(
        self,
        *,
        lease_generation: int = 0,
        attempt_id: str,
        allocation_id: str,
        settlement_id: str,
        phase: str,
        entry_kind: str,
        usage: Mapping[str, int],
    ) -> bool:
        """Idempotently insert a budget settlement/release/unknown_hold row by PK."""
        if entry_kind not in {"settle", "release", "unknown_hold"}:
            raise ValueError(f"Unsupported budget entry_kind: {entry_kind!r}")
        now = utc_now_iso()
        with self._write_tx():
            att = self.get_research_attempt(attempt_id)
            if att is None or att.lease_generation != lease_generation:
                return False
            existing = self._conn.execute(
                """
                SELECT * FROM research_budget_ledger
                WHERE allocation_id = ? AND settlement_id = ?
                """,
                (allocation_id, settlement_id),
            ).fetchone()
            if existing is not None:
                return False
            closed = self._conn.execute(
                """
                SELECT 1 FROM research_budget_ledger
                WHERE allocation_id = ? AND entry_kind IN ('settle', 'release')
                LIMIT 1
                """,
                (allocation_id,),
            ).fetchone()
            if closed is not None:
                return False
            self._conn.execute(
                """
                INSERT INTO research_budget_ledger (
                    allocation_id, settlement_id, attempt_id, phase, entry_kind,
                    wall_seconds, cpu_seconds, gpu_seconds, tokens, trials,
                    parallelism, output_bytes, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    allocation_id,
                    settlement_id,
                    attempt_id,
                    phase,
                    entry_kind,
                    int(usage.get("wall_seconds", 0)),
                    int(usage.get("cpu_seconds", 0)),
                    int(usage.get("gpu_seconds", 0)),
                    int(usage.get("tokens", 0)),
                    int(usage.get("trials", 0)),
                    int(usage.get("parallelism", 0)),
                    int(usage.get("output_bytes", 0)),
                    now,
                ),
            )
            return True

    def list_research_managed_spec_ids(self, *, project_id: str | None = None) -> set[str]:
        """Return uppercase spec IDs with any durable row in `research_attempts`."""
        with self._lock:
            try:
                if project_id is not None:
                    rows = self._conn.execute(
                        "SELECT DISTINCT spec_id FROM research_attempts WHERE project_id = ?",
                        (project_id.strip(),),
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        "SELECT DISTINCT spec_id FROM research_attempts"
                    ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return set()
                raise
        return {str(row["spec_id"]).strip().upper() for row in rows if row["spec_id"]}

    def has_research_attempts(self, spec_id: str, *, project_id: str | None = None) -> bool:
        """Return True iff durable `research_attempts` contains any row for `spec_id`."""
        with self._lock:
            try:
                if project_id is not None:
                    row = self._conn.execute(
                        """
                        SELECT 1 FROM research_attempts
                        WHERE project_id = ? AND spec_id = ?
                        LIMIT 1
                        """,
                        (project_id.strip(), spec_id.strip().upper()),
                    ).fetchone()
                else:
                    row = self._conn.execute(
                        """
                        SELECT 1 FROM research_attempts
                        WHERE spec_id = ?
                        LIMIT 1
                        """,
                        (spec_id.strip().upper(),),
                    ).fetchone()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return False
                raise
        return row is not None

    def get_latest_research_attempt(
        self, spec_id: str, *, project_id: str | None = None
    ) -> ResearchAttemptRecord | None:
        """Return the newest research attempt for `spec_id` (by epoch desc)."""
        with self._lock:
            try:
                if project_id is not None:
                    row = self._conn.execute(
                        """
                        SELECT * FROM research_attempts
                        WHERE project_id = ? AND spec_id = ?
                        ORDER BY epoch DESC, created_at DESC
                        LIMIT 1
                        """,
                        (project_id.strip(), spec_id.strip().upper()),
                    ).fetchone()
                else:
                    row = self._conn.execute(
                        """
                        SELECT * FROM research_attempts
                        WHERE spec_id = ?
                        ORDER BY epoch DESC, created_at DESC
                        LIMIT 1
                        """,
                        (spec_id.strip().upper(),),
                    ).fetchone()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return None
                raise
        return self._row_to_research_attempt(row) if row is not None else None

    def list_active_research_attempts(
        self, *, project_id: str | None = None
    ) -> list[ResearchAttemptRecord]:
        """List all non-terminal research attempts regardless of lease expiry."""
        with self._lock:
            try:
                if project_id is not None:
                    rows = self._conn.execute(
                        """
                        SELECT * FROM research_attempts
                        WHERE project_id = ?
                          AND substate NOT IN ('decided', 'cancelled', 'failed', 'closed')
                        ORDER BY created_at ASC, epoch ASC
                        """,
                        (project_id.strip(),),
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        """
                        SELECT * FROM research_attempts
                        WHERE substate NOT IN ('decided', 'cancelled', 'failed', 'closed')
                        ORDER BY created_at ASC, epoch ASC
                        """
                    ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return []
                raise
        return [self._row_to_research_attempt(row) for row in rows]

    def update_research_attempt(
        self,
        attempt_id: str,
        epoch: int,
        *,
        lease_generation: int = 0,
        substate: str | None = None,
        job_handle: str | None = None,
        lease_until: str | None = None,
        last_seq: int | None = None,
        deadline_at: str | None = None,
        bundle_sha: str | None = None,
        audit_sha: str | None = None,
        auditor_report_sha: str | None = None,
        skeptic_report_sha: str | None = None,
        verdict_json: str | None = None,
        expected_substates: Sequence[str] | None = None,
    ) -> ResearchAttemptRecord | None:
        """Fenced CAS update for a `research_attempts` row."""
        now = utc_now_iso()
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [now]
        if substate is not None:
            sets.append("substate = ?")
            params.append(substate)
        if job_handle is not None:
            sets.append("job_handle = ?")
            params.append(job_handle)
        if lease_until is not None:
            sets.append("lease_until = ?")
            params.append(lease_until)
        if last_seq is not None:
            sets.append("last_seq = MAX(last_seq, ?)")
            params.append(int(last_seq))
        if deadline_at is not None:
            sets.append("deadline_at = ?")
            params.append(deadline_at)
        if bundle_sha is not None:
            sets.append("bundle_sha = ?")
            params.append(bundle_sha)
        if audit_sha is not None:
            sets.append("audit_sha = ?")
            params.append(audit_sha)
        if auditor_report_sha is not None:
            sets.append("auditor_report_sha = ?")
            params.append(auditor_report_sha)
        if skeptic_report_sha is not None:
            sets.append("skeptic_report_sha = ?")
            params.append(skeptic_report_sha)
        if verdict_json is not None:
            sets.append("verdict_json = ?")
            params.append(verdict_json)

        where = ["attempt_id = ?", "epoch = ?", "lease_generation = ?"]
        params.extend([attempt_id, int(epoch), lease_generation])
        if expected_substates is not None:
            clean_subs = list(expected_substates)
            if not clean_subs:
                return None
            placeholders = ",".join("?" for _ in clean_subs)
            where.append(f"substate IN ({placeholders})")
            params.extend(clean_subs)

        with self._write_tx():
            cur = self._conn.execute(
                f"UPDATE research_attempts SET {', '.join(sets)} WHERE {' AND '.join(where)}",
                params,
            )
            if cur.rowcount != 1:
                return None
            row = self._conn.execute(
                "SELECT * FROM research_attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            return self._row_to_research_attempt(row) if row is not None else None

    def renew_research_attempt_lease(
        self,
        attempt_id: str,
        epoch: int,
        *,
        lease_generation: int = 0,
        recovered_handle: str | None = None,
        lease_ttl_sec: float | int = DEFAULT_RUN_LEASE_TTL_SEC,
        lease_owner_pid: int | None = None,
        expected_substates: Sequence[str] | None = None,
    ) -> ResearchAttemptRecord | None:
        """Atomically renew `research_attempts.lease_until` and its owning `runs` lease."""
        now_dt = datetime.now(UTC)
        now = _format_utc_iso(now_dt)
        lease_until = _format_utc_iso(now_dt + timedelta(seconds=float(lease_ttl_sec)))
        owner_pid = os.getpid() if lease_owner_pid is None else lease_owner_pid

        with self._write_tx():
            att = self.get_research_attempt(attempt_id)
            if (
                att is None
                or att.epoch != epoch
                or att.lease_generation != lease_generation
                or att.substate
                not in {"staging", "launching", "executing", "collecting", "auditing"}
                or (expected_substates is not None and att.substate not in expected_substates)
            ):
                return None
            run = self.get_run(att.run_id)
            if run is None:
                return None
            recovering = recovered_handle is not None
            uncertain = (
                run.phase == RunPhase.NEEDS_HUMAN
                and run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
                and att.lookup_uncertain
            )
            if run.phase != RunPhase.RESEARCHING and not (recovering and uncertain):
                return None
            if recovering and att.job_handle and att.job_handle != recovered_handle:
                return None
            expiry = parse_iso_utc(att.lease_until) if att.lease_until else None
            expired = uncertain or expiry is None or expiry <= now_dt
            if expired and not recovering:
                return None
            self._conn.execute(
                """
                UPDATE research_attempts
                SET lease_until = ?, updated_at = ?, lease_generation = lease_generation + ?,
                    job_handle = COALESCE(?, job_handle),
                    substate = CASE WHEN ? THEN 'executing' ELSE substate END,
                    verdict_json = CASE WHEN ? THEN NULL ELSE verdict_json END
                WHERE attempt_id = ? AND epoch = ? AND lease_generation = ?
                """,
                (
                    lease_until,
                    now,
                    int(expired),
                    recovered_handle,
                    recovering,
                    uncertain,
                    attempt_id,
                    epoch,
                    lease_generation,
                ),
            )
            if uncertain:
                run = run.model_copy(
                    update={
                        "phase": RunPhase.RESEARCHING,
                        "needs_human_gate": None,
                        "status_reason": "",
                        "suggested_cli": None,
                    }
                )
            self.update_run(
                run.model_copy(
                    update={"lease_expires_at": lease_until, "lease_owner_pid": owner_pid}
                ),
                preserve_newer_lease=False,
            )
            return self.get_research_attempt(attempt_id)

    def record_research_trial(
        self,
        *,
        lease_generation: int = 0,
        attempt_id: str,
        project_id: str,
        spec_id: str,
        run_id: str,
        trial: ExperimentTrial,
        seq_hash: str,
        owner: str | None = None,
    ) -> bool:
        """Idempotently persist a verified trial and emit redacted `research.trial_recorded`."""
        now = utc_now_iso()
        evidence_json = json.dumps(list(trial.evidence_digests))
        with self._write_tx():
            att = self.get_research_attempt(attempt_id)
            if (
                att is None
                or att.run_id != run_id
                or att.lease_generation != lease_generation
                or att.substate in {"failed", "awaiting_decision", "cancelled", "closed", "decided"}
            ):
                return False
            existing = self._conn.execute(
                """
                SELECT trial_id, seq, seq_hash FROM research_trials
                WHERE attempt_id = ? AND (trial_id = ? OR seq = ?)
                """,
                (attempt_id, trial.trial_id, trial.seq),
            ).fetchone()
            if existing is not None:
                if (
                    existing["trial_id"] != trial.trial_id
                    or int(existing["seq"]) != trial.seq
                    or str(existing["seq_hash"]) != seq_hash
                ):
                    raise ValueError(
                        f"Conflicting replay for trial {trial.trial_id!r} on {attempt_id!r}"
                    )
                return False
            limit = self._conn.execute(
                """SELECT trials FROM research_budget_ledger
                   WHERE attempt_id = ? AND entry_kind = 'reserve'
                     AND phase IN ('search', 'staging')""",
                (attempt_id,),
            ).fetchone()
            if (
                limit
                and limit[0]
                and self._conn.execute(
                    "SELECT COUNT(*) FROM research_trials WHERE attempt_id = ?", (attempt_id,)
                ).fetchone()[0]
                >= limit[0]
            ):
                raise ValueError("Search trial reservation exceeded")
            self._conn.execute(
                """
                INSERT INTO research_trials (
                    attempt_id, trial_id, parent_trial_id, seq, seq_hash,
                    candidate_sha, seed, claimed_score, state, evidence_json, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    trial.trial_id,
                    trial.parent_trial_id,
                    trial.seq,
                    seq_hash,
                    trial.candidate_sha,
                    trial.seed,
                    trial.claimed_score,
                    trial.state,
                    evidence_json,
                    now,
                ),
            )
            self._conn.execute(
                """
                UPDATE research_attempts
                SET last_seq = MAX(last_seq, ?), updated_at = ?
                WHERE attempt_id = ?
                """,
                (trial.seq, now, attempt_id),
            )
            payload = {
                "project_id": project_id,
                "owner": redact_text(owner) if owner else None,
                "spec_id": spec_id,
                "run_id": run_id,
                "attempt_id": attempt_id,
                "seq": trial.seq,
                "trial_id": redact_text(trial.trial_id)[:128],
                "state": trial.state,
                "claimed_score": trial.claimed_score,
            }
            event = self._insert_event(
                "research.trial_recorded",
                _bound_redacted_excerpt(
                    f"Recorded trial {trial.trial_id} (seq={trial.seq}, state={trial.state}) "
                    f"for {spec_id}.",
                    400,
                ),
                spec_id,
                run_id,
                payload,
            )
            subscribers = list(self._subscribers)
        self._broadcast_event(subscribers, event)
        return True

    def list_research_trials(self, attempt_id: str) -> list[dict[str, Any]]:
        """List recorded research trials ordered by `seq ASC`."""
        with self._lock:
            try:
                rows = self._conn.execute(
                    """
                    SELECT * FROM research_trials
                    WHERE attempt_id = ?
                    ORDER BY seq ASC, trial_id ASC
                    """,
                    (attempt_id,),
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return []
                raise
        return [dict(row) for row in rows]

    def record_research_audit_and_pause(
        self,
        *,
        lease_generation: int = 0,
        attempt_id: str,
        epoch: int,
        run_id: str,
        project_id: str,
        spec_id: str,
        owner: str | None,
        bundle_sha: str,
        audit_sha: str,
        auditor_report_sha: str | None,
        skeptic_report_sha: str | None = None,
        verdict_payload: Mapping[str, Any],
        reason: str,
        suggested_cli: str,
        finding: str,
        admissible_actions: Sequence[str],
        settle_replay: Callable[[], bool] | None = None,
    ) -> tuple[RunRecord, ResearchAttemptRecord] | None:
        """Atomically persist audit verdict, pause at Gate #5, and emit redacted events."""
        now = utc_now_iso()
        redacted_reason = bound_redacted_research_text(reason, max_chars=1200)
        redacted_verdict_json = json.dumps(
            redact_payload(dict(verdict_payload)), sort_keys=True, ensure_ascii=False
        )
        with self._write_tx():
            run = self.get_run(run_id)
            current = self.get_research_attempt(attempt_id)
            if (
                run is None
                or run.spec_id != spec_id
                or current is None
                or current.run_id != run_id
                or current.spec_id != spec_id
                or current.epoch != epoch
                or current.lease_generation != lease_generation
                or run.phase in {RunPhase.ABORTED, RunPhase.RESEARCH_CLOSED}
            ):
                return None
            if current.project_id != project_id or current.substate == "failed":
                return None
            cur = self._conn.execute(
                """
                UPDATE research_attempts
                SET substate = 'awaiting_decision',
                    bundle_sha = ?,
                    audit_sha = ?,
                    auditor_report_sha = ?,
                    skeptic_report_sha = ?,
                    verdict_json = ?,
                    updated_at = ?
                WHERE attempt_id = ?
                  AND epoch = ?
                  AND substate NOT IN ('decided', 'cancelled', 'closed')
                """,
                (
                    bundle_sha,
                    audit_sha,
                    auditor_report_sha,
                    skeptic_report_sha,
                    redacted_verdict_json,
                    now,
                    attempt_id,
                    int(epoch),
                ),
            )
            if cur.rowcount != 1:
                return None
            if settle_replay is not None:
                settle_replay()
            paused_run = self.update_run(
                run.model_copy(
                    update={
                        "phase": RunPhase.NEEDS_HUMAN,
                        "needs_human_gate": NeedsHumanGate.RESEARCH_DECISION_REQUIRED,
                        "status_reason": redacted_reason,
                        "suggested_cli": redact_research_text(suggested_cli),
                        "had_human_intervention": True,
                        "pause_revision": run.pause_revision + 1,
                        "lease_expires_at": None,
                        "lease_owner_pid": None,
                    }
                ),
                preserve_newer_lease=False,
            )
            att_row = self._conn.execute(
                "SELECT * FROM research_attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            assert att_row is not None
            att = self._row_to_research_attempt(att_row)

            audited_payload = {
                "project_id": project_id,
                "owner": redact_text(owner) if owner else None,
                "spec_id": spec_id,
                "run_id": run_id,
                "attempt_id": attempt_id,
                "revision": att.active_revision,
                "bundle_sha": bundle_sha,
                "audit_sha": audit_sha,
                "auditor_report_sha": att.auditor_report_sha,
                "skeptic_report_sha": att.skeptic_report_sha,
                "finding": finding,
                "admissible_actions": list(admissible_actions),
            }
            ev_audited = self._insert_event(
                "research.audited",
                _bound_redacted_excerpt(
                    f"Audited {spec_id} ({attempt_id}): finding={finding}.", 400
                ),
                spec_id,
                run_id,
                audited_payload,
            )
            ev_needs = self._insert_event(
                "run.needs_human",
                redacted_reason,
                spec_id,
                run_id,
                {
                    "gate": NeedsHumanGate.RESEARCH_DECISION_REQUIRED.value,
                    "suggested_cli": paused_run.suggested_cli,
                    "pause_revision": paused_run.pause_revision,
                    "attempt_id": attempt_id,
                    "audit_sha": audit_sha,
                    "finding": finding,
                },
            )
            subscribers = list(self._subscribers)
        self._broadcast_event(subscribers, ev_audited)
        self._broadcast_event(subscribers, ev_needs)
        return paused_run, att

    def record_research_infra_pause(
        self,
        *,
        lease_generation: int = 0,
        attempt_id: str,
        epoch: int,
        run_id: str,
        spec_id: str,
        reason: str,
        suggested_cli: str,
        outcome: str = "infra_aborted",
        new_substate: str | None = "failed",
        request_unrecoverable: bool = False,
    ) -> tuple[RunRecord, ResearchAttemptRecord] | None:
        """Pause a research run at `CIRCUIT_BREAKER_TRIPPED` with tagged `outcome`."""
        now = utc_now_iso()
        redacted_reason = bound_redacted_research_text(reason, max_chars=1200)
        meta_json = json.dumps(
            redact_payload(
                {
                    "outcome": outcome,
                    "reason": redacted_reason,
                    "recorded_at": now,
                    "request_unrecoverable": request_unrecoverable,
                }
            ),
            sort_keys=True,
            ensure_ascii=False,
        )
        with self._write_tx():
            run = self.get_run(run_id)
            current = self.get_research_attempt(attempt_id)
            if (
                run is None
                or run.spec_id != spec_id
                or current is None
                or current.run_id != run_id
                or current.spec_id != spec_id
                or current.epoch != epoch
                or current.lease_generation != lease_generation
                or run.phase in {RunPhase.ABORTED, RunPhase.RESEARCH_CLOSED}
            ):
                return None
            if current.audit_sha or current.substate in {
                "awaiting_decision",
                "decided",
                "cancelled",
                "closed",
                "failed",
            }:
                return None
            if (
                new_substate is None
                and current.lookup_uncertain
                and run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
            ):
                return run, current
            self._conn.execute(
                """
                UPDATE research_attempts
                SET substate = COALESCE(?, substate), verdict_json = ?,
                    lease_until = NULL, updated_at = ?
                WHERE attempt_id = ? AND epoch = ?
                """,
                (new_substate, meta_json, now, attempt_id, epoch),
            )
            paused_run = self.update_run(
                run.model_copy(
                    update={
                        "phase": RunPhase.NEEDS_HUMAN,
                        "needs_human_gate": NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        "status_reason": redacted_reason,
                        "suggested_cli": redact_research_text(suggested_cli),
                        "had_human_intervention": True,
                        "pause_revision": run.pause_revision + 1,
                        "lease_expires_at": None,
                        "lease_owner_pid": None,
                    }
                ),
                preserve_newer_lease=False,
            )
            att_row = self._conn.execute(
                "SELECT * FROM research_attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            assert att_row is not None
            att = self._row_to_research_attempt(att_row)
            ev_needs = self._insert_event(
                "run.needs_human",
                redacted_reason,
                spec_id,
                run_id,
                {
                    "gate": NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED.value,
                    "suggested_cli": paused_run.suggested_cli,
                    "pause_revision": paused_run.pause_revision,
                    "attempt_id": attempt_id,
                    "outcome": outcome,
                },
            )
            subscribers = list(self._subscribers)
        self._broadcast_event(subscribers, ev_needs)
        return paused_run, att

    def commit_research_decision(
        self,
        *,
        attempt_id: str,
        epoch: int,
        expected_revision: int,
        decision_sha: str,
        action: str,
        target_kind: str | None,
        actor: str | None,
        reason: str,
        verdict_json: str,
        rendered_digests: Mapping[str, str],
        outbox_rows: Sequence[Mapping[str, Any]],
        project_id: str,
        spec_id: str,
        run_id: str,
        owner: str | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
        """Atomically persist immutable `research_decisions` (+ `research_outbox` for terminals).

        For `DEFER`: settles in one `BEGIN IMMEDIATE` transaction (`status='applied'`,
        `active_revision += 1`, `research.decided` event, ZERO outbox rows).
        Returns `(decision_row, outbox_rows, newly_created)`.
        """
        now = utc_now_iso()
        clean_action = action.strip().upper()
        # Replay compares the full redacted rationale bound into decision_sha.
        redacted_reason = redact_research_text(reason)
        redacted_actor = redact_text(actor) if actor else None
        try:
            parsed_verdict = json.loads(verdict_json)
            safe_verdict_json = json.dumps(
                redact_payload(parsed_verdict), sort_keys=True, ensure_ascii=False
            )
        except Exception:
            safe_verdict_json = json.dumps(
                {"raw": redact_text(verdict_json)}, sort_keys=True, ensure_ascii=False
            )
        event_to_broadcast: RuntimeEvent | None = None
        subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[RuntimeEvent]]] = []

        with self._write_tx():
            existing_dec = self._conn.execute(
                "SELECT * FROM research_decisions WHERE decision_sha = ?",
                (decision_sha,),
            ).fetchone()
            if existing_dec is not None:
                if (
                    str(existing_dec["attempt_id"]) != attempt_id
                    or str(existing_dec["action"]).upper() != clean_action
                ):
                    raise ValueError(
                        f"decision_sha {decision_sha!r} already exists for a different decision."
                    )
                existing_outbox = [
                    dict(r)
                    for r in self._conn.execute(
                        """
                        SELECT * FROM research_outbox
                        WHERE decision_sha = ?
                        ORDER BY effect_key ASC
                        """,
                        (decision_sha,),
                    ).fetchall()
                ]
                return dict(existing_dec), existing_outbox, False

            att_row = self._conn.execute(
                "SELECT * FROM research_attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            if att_row is None:
                raise ValueError(f"Research attempt {attempt_id!r} not found.")
            if int(att_row["epoch"]) != int(epoch):
                raise ValueError(
                    f"Epoch mismatch for {attempt_id!r}: expected {epoch}, "
                    f"live epoch is {int(att_row['epoch'])}."
                )
            if int(att_row["active_revision"]) != int(expected_revision):
                raise ValueError(
                    f"Stale revision for {attempt_id!r}: expected {expected_revision}, "
                    f"live active_revision is {int(att_row['active_revision'])}."
                )
            live_substate = str(att_row["substate"])
            if live_substate in {"decided", "cancelled", "closed"}:
                raise ValueError(
                    f"Research attempt {attempt_id!r} is already terminal ({live_substate!r})."
                )

            next_revision = int(expected_revision) + 1
            if clean_action == "DEFER":
                if outbox_rows:
                    raise ValueError("DEFER decision must produce zero research_outbox rows.")
                self._conn.execute(
                    """
                    INSERT INTO research_decisions (
                        attempt_id, revision, decision_sha, action, target_kind,
                        actor, reason, verdict_json, rendered_digests_json,
                        status, created_at, applied_at
                    ) VALUES (?, ?, ?, 'DEFER', NULL, ?, ?, ?, '{}', 'applied', ?, ?)
                    """,
                    (
                        attempt_id,
                        next_revision,
                        decision_sha,
                        redacted_actor,
                        redacted_reason,
                        safe_verdict_json,
                        now,
                        now,
                    ),
                )
                self._conn.execute(
                    """
                    UPDATE research_attempts
                    SET active_revision = ?, updated_at = ?
                    WHERE attempt_id = ? AND epoch = ? AND active_revision = ?
                    """,
                    (next_revision, now, attempt_id, int(epoch), int(expected_revision)),
                )
                event_to_broadcast = self._insert_event(
                    "research.decided",
                    _bound_redacted_excerpt(
                        f"Deferred decision on {spec_id} ({attempt_id}, rev={next_revision}).",
                        400,
                    ),
                    spec_id,
                    run_id,
                    {
                        "project_id": project_id,
                        "owner": redact_text(owner) if owner else None,
                        "spec_id": spec_id,
                        "run_id": run_id,
                        "attempt_id": attempt_id,
                        "revision": next_revision,
                        "action": "DEFER",
                        "decision_sha": decision_sha,
                        "actor": redacted_actor,
                    },
                )
                subscribers = list(self._subscribers)
                dec_row = self._conn.execute(
                    "SELECT * FROM research_decisions WHERE decision_sha = ?",
                    (decision_sha,),
                ).fetchone()
                assert dec_row is not None
                result_dec = dict(dec_row)
                result_outbox: list[dict[str, Any]] = []
            else:
                self._conn.execute(
                    """
                    INSERT INTO research_decisions (
                        attempt_id, revision, decision_sha, action, target_kind,
                        actor, reason, verdict_json, rendered_digests_json,
                        status, created_at, applied_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, NULL)
                    """,
                    (
                        attempt_id,
                        next_revision,
                        decision_sha,
                        clean_action,
                        target_kind,
                        redacted_actor,
                        redacted_reason,
                        safe_verdict_json,
                        json.dumps(dict(rendered_digests), sort_keys=True),
                        now,
                    ),
                )
                for ob in outbox_rows:
                    self._conn.execute(
                        """
                        INSERT INTO research_outbox (
                            decision_sha, effect_key, effect_kind, spec_id,
                            canonical_target, reserved_spec_id, expected_digest,
                            status, payload_json, created_at, applied_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, NULL)
                        """,
                        (
                            decision_sha,
                            str(ob["effect_key"]),
                            str(ob["effect_kind"]),
                            spec_id.strip().upper(),
                            ob.get("canonical_target"),
                            ob.get("reserved_spec_id"),
                            ob.get("expected_digest"),
                            json.dumps(ob.get("payload", {}), sort_keys=True, ensure_ascii=False),
                            now,
                        ),
                    )
                self._conn.execute(
                    """
                    UPDATE research_attempts
                    SET substate = 'decided',
                        active_revision = ?,
                        updated_at = ?
                    WHERE attempt_id = ? AND epoch = ? AND active_revision = ?
                    """,
                    (next_revision, now, attempt_id, int(epoch), int(expected_revision)),
                )
                dec_row = self._conn.execute(
                    "SELECT * FROM research_decisions WHERE decision_sha = ?",
                    (decision_sha,),
                ).fetchone()
                assert dec_row is not None
                result_dec = dict(dec_row)
                result_outbox = [
                    dict(r)
                    for r in self._conn.execute(
                        """
                        SELECT * FROM research_outbox
                        WHERE decision_sha = ?
                        ORDER BY effect_key ASC
                        """,
                        (decision_sha,),
                    ).fetchall()
                ]

        if event_to_broadcast is not None:
            self._broadcast_event(subscribers, event_to_broadcast)
        return result_dec, result_outbox, True

    def list_research_decisions(
        self,
        *,
        attempt_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """List research decisions (graceful empty list on pre-v9 DBs)."""
        clauses: list[str] = []
        params: list[Any] = []
        if attempt_id is not None:
            clauses.append("attempt_id = ?")
            params.append(attempt_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            try:
                rows = self._conn.execute(
                    f"""
                    SELECT * FROM research_decisions
                    {where}
                    ORDER BY created_at ASC, revision ASC
                    """,
                    params,
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return []
                raise
        return [dict(row) for row in rows]

    def list_research_outbox(
        self,
        *,
        decision_sha: str | None = None,
        status: str | None = None,
        spec_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List research outbox rows ordered deterministically by `effect_key`."""
        clauses: list[str] = []
        params: list[Any] = []
        if decision_sha is not None:
            clauses.append("decision_sha = ?")
            params.append(decision_sha)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if spec_id is not None:
            clauses.append("spec_id = ?")
            params.append(spec_id.strip().upper())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            try:
                rows = self._conn.execute(
                    f"""
                    SELECT * FROM research_outbox
                    {where}
                    ORDER BY created_at ASC, decision_sha ASC, effect_key ASC
                    """,
                    params,
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return []
                raise
        return [dict(row) for row in rows]

    def find_applied_promote_seed_binding(
        self,
        *,
        project_id: str,
        reserved_spec_id: str,
    ) -> dict[str, Any] | None:
        """Return verified applied `PROMOTE` reservation metadata for `reserved_spec_id`."""
        clean_project = project_id.strip()
        clean_spec_id = reserved_spec_id.strip().upper()
        if not clean_project or not clean_spec_id:
            return None
        with self._lock:
            try:
                row = self._conn.execute(
                    """
                    SELECT
                        d.decision_sha AS decision_sha,
                        d.action AS decision_action,
                        d.status AS decision_status,
                        o.status AS spec_outbox_status,
                        o.reserved_spec_id AS reserved_spec_id,
                        o.payload_json AS spec_payload_json,
                        a.project_id AS project_id,
                        a.spec_id AS source_spec_id,
                        a.attempt_id AS source_attempt_id,
                        a.audit_sha AS audit_sha,
                        a.base_oid AS base_oid,
                        a.auditor_report_sha AS auditor_report_sha,
                        a.skeptic_report_sha AS skeptic_report_sha,
                        a.substate AS attempt_substate
                    FROM research_outbox AS o
                    JOIN research_decisions AS d ON d.decision_sha = o.decision_sha
                    JOIN research_attempts AS a ON a.attempt_id = d.attempt_id
                    WHERE o.effect_kind = 'spec_proposal'
                      AND o.reserved_spec_id = ?
                      AND o.status = 'applied'
                      AND d.action = 'PROMOTE'
                      AND d.status = 'applied'
                      AND a.project_id = ?
                    LIMIT 1
                    """,
                    (clean_spec_id, clean_project),
                ).fetchone()
                if row is None:
                    return None
                ev_row = self._conn.execute(
                    """
                    SELECT status, expected_digest
                    FROM research_outbox
                    WHERE decision_sha = ?
                      AND effect_kind = 'spike_evidence'
                    LIMIT 1
                    """,
                    (str(row["decision_sha"]),),
                ).fetchone()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return None
                raise

        if ev_row is None:
            return None
        try:
            payload = json.loads(str(row["spec_payload_json"] or "{}"))
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None
        seed_meta = payload.get("seed_binding")
        if not isinstance(seed_meta, dict):
            return None
        if (
            seed_meta.get("source_spec_id") != row["source_spec_id"]
            or seed_meta.get("source_attempt_id") != row["source_attempt_id"]
            or seed_meta.get("audit_sha") != row["audit_sha"]
            or seed_meta.get("base_oid") != row["base_oid"]
        ):
            return None
        return {
            "project_id": str(row["project_id"]),
            "reserved_spec_id": str(row["reserved_spec_id"]),
            "decision_sha": str(row["decision_sha"]),
            "decision_action": str(row["decision_action"]),
            "decision_status": str(row["decision_status"]),
            "spec_outbox_status": str(row["spec_outbox_status"]),
            "evidence_outbox_status": str(ev_row["status"]),
            "evidence_outbox_digest": str(ev_row["expected_digest"] or ""),
            "source_spec_id": str(row["source_spec_id"]),
            "source_attempt_id": str(row["source_attempt_id"]),
            "audit_sha": str(row["audit_sha"] or ""),
            "base_oid": str(row["base_oid"] or ""),
            "seed_patch_sha": str(seed_meta.get("seed_patch_sha") or ""),
            "evidence_sha": str(seed_meta.get("evidence_sha") or ""),
            "auditor_report_sha": row["auditor_report_sha"],
            "skeptic_report_sha": row["skeptic_report_sha"],
            "attempt_substate": str(row["attempt_substate"] or ""),
        }

    def list_pending_terminal_research_decisions(
        self, *, project_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Return all pending terminal `research_decisions` (excluding `DEFER`)."""
        with self._lock:
            try:
                if project_id is not None:
                    rows = self._conn.execute(
                        """
                        SELECT d.*, a.project_id, a.spec_id, a.run_id, a.epoch
                        FROM research_decisions AS d
                        JOIN research_attempts AS a ON a.attempt_id = d.attempt_id
                        WHERE d.status = 'pending'
                          AND d.action != 'DEFER'
                          AND a.project_id = ?
                        ORDER BY d.created_at ASC, d.revision ASC
                        """,
                        (project_id.strip(),),
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        """
                        SELECT d.*, a.project_id, a.spec_id, a.run_id, a.epoch
                        FROM research_decisions AS d
                        JOIN research_attempts AS a ON a.attempt_id = d.attempt_id
                        WHERE d.status = 'pending'
                          AND d.action != 'DEFER'
                        ORDER BY d.created_at ASC, d.revision ASC
                        """
                    ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return []
                raise
        return [dict(row) for row in rows]

    def halt_research_outbox(
        self, attempt: ResearchAttemptRecord, decision_sha: str, error: str
    ) -> None:
        """Stop automatic replay on conflict. Explicit replay of this SHA remains possible."""
        with self._write_tx():
            changed = self._conn.execute(
                "UPDATE research_decisions SET status = 'conflict' "
                "WHERE decision_sha = ? AND attempt_id = ? AND status = 'pending'",
                (decision_sha, attempt.attempt_id),
            )
            if not changed.rowcount:
                return
            detail = _bound_redacted_excerpt(error, 600)
            event = self._insert_event(
                "research.outbox_conflict",
                f"Halted pending research outbox recovery for {attempt.spec_id}: {detail}",
                attempt.spec_id,
                attempt.run_id,
                {
                    "project_id": attempt.project_id,
                    "spec_id": attempt.spec_id,
                    "run_id": attempt.run_id,
                    "attempt_id": attempt.attempt_id,
                    "decision_sha": decision_sha,
                    "error": detail,
                },
            )
            subscribers = list(self._subscribers)
        self._broadcast_event(subscribers, event)

    def mark_research_outbox_applied(
        self,
        decision_sha: str,
        effect_key: str,
    ) -> bool:
        """Mark one `research_outbox` effect row as `applied` idempotently."""
        now = utc_now_iso()
        with self._write_tx():
            cur = self._conn.execute(
                """
                UPDATE research_outbox
                SET status = 'applied', applied_at = COALESCE(applied_at, ?)
                WHERE decision_sha = ? AND effect_key = ? AND status = 'pending'
                """,
                (now, decision_sha, effect_key),
            )
            return cur.rowcount == 1

    def finalize_terminal_research_close_in_store(
        self,
        *,
        attempt_id: str,
        epoch: int,
        run_id: str,
        decision_sha: str,
        action: str,
        project_id: str,
        spec_id: str,
        owner: str | None,
        revision: int,
        actor: str | None,
        reason: str,
        created_spec_id: str | None = None,
        written_files: Sequence[str] = (),
    ) -> tuple[RunRecord, ResearchAttemptRecord]:
        """Idempotently close attempt/decision as RESEARCH_CLOSED and emit one event."""
        now = utc_now_iso()
        redacted_reason = bound_redacted_research_text(reason, max_chars=1200)
        event_to_broadcast: RuntimeEvent | None = None
        subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[RuntimeEvent]]] = []

        with self._write_tx():
            decision = self._conn.execute(
                "SELECT 1 FROM research_decisions WHERE decision_sha = ? AND attempt_id = ? "
                "AND revision = ? AND action = ? AND action != 'DEFER'",
                (decision_sha, attempt_id, revision, action),
            ).fetchone()
            if decision is None:
                raise ValueError("Terminal research decision mismatch")
            dec_cur = self._conn.execute(
                """
                UPDATE research_decisions
                SET status = 'applied', applied_at = COALESCE(applied_at, ?)
                WHERE decision_sha = ? AND status != 'applied'
                """,
                (now, decision_sha),
            )
            att_cur = self._conn.execute(
                """
                UPDATE research_attempts
                SET substate = 'closed', lease_until = NULL, updated_at = ?
                WHERE attempt_id = ? AND epoch = ? AND run_id = ? AND project_id = ? AND spec_id = ?
                  AND active_revision = ? AND substate IN ('decided','closed')
                """,
                (now, attempt_id, int(epoch), run_id, project_id, spec_id, revision),
            )
            if att_cur.rowcount != 1:
                raise ValueError("Stale terminal research attempt or epoch")
            run = self.get_run(run_id)
            if run is None:
                raise ValueError(f"Run {run_id!r} not found during terminal research close")
            closed_run = self.update_run(
                run.model_copy(
                    update={
                        "phase": RunPhase.RESEARCH_CLOSED,
                        "needs_human_gate": None,
                        "status_reason": redacted_reason,
                        "suggested_cli": None,
                        "lease_expires_at": None,
                        "lease_owner_pid": None,
                        "finished_at": run.finished_at or now,
                    }
                ),
                preserve_newer_lease=False,
            )
            att_row = self._conn.execute(
                "SELECT * FROM research_attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            assert att_row is not None
            att = self._row_to_research_attempt(att_row)

            # Emit at most one `research.decided` event per `decision_sha`.
            emit_needed = dec_cur.rowcount == 1
            if not emit_needed:
                prior_events = self._conn.execute(
                    """
                    SELECT payload_json FROM events
                    WHERE event_type = 'research.decided' AND run_id = ?
                    """,
                    (run_id,),
                ).fetchall()
                already_emitted = any(
                    json.loads(str(r["payload_json"])).get("decision_sha") == decision_sha
                    for r in prior_events
                )
                emit_needed = not already_emitted
            if emit_needed:
                event_to_broadcast = self._insert_event(
                    "research.decided",
                    _bound_redacted_excerpt(
                        f"Closed research {spec_id} ({attempt_id}) via {action}.", 400
                    ),
                    spec_id,
                    run_id,
                    {
                        "project_id": project_id,
                        "owner": redact_text(owner) if owner else None,
                        "spec_id": spec_id,
                        "run_id": run_id,
                        "attempt_id": attempt_id,
                        "revision": revision,
                        "action": action,
                        "decision_sha": decision_sha,
                        "actor": redact_text(actor) if actor else None,
                        "created_spec_id": created_spec_id,
                        "written_files": [redact_text(p) for p in written_files],
                    },
                )
                subscribers = list(self._subscribers)

        if event_to_broadcast is not None:
            self._broadcast_event(subscribers, event_to_broadcast)
        return closed_run, att

    def abort_absent_research_attempt(
        self, attempt: ResearchAttemptRecord, *, reason: str, release: Callable[[], None]
    ) -> RunRecord | None:
        """Abort only the observed staging/confirmed-absent attempt, without a CANCEL decision."""
        with self._write_tx():
            current = self.get_research_attempt(attempt.attempt_id)
            run = self.get_run(attempt.run_id)
            if (
                current is None
                or run is None
                or current.run_id != run.id
                or current.substate != attempt.substate
                or current.request_sha != attempt.request_sha
                or current.job_handle != attempt.job_handle
                or (current.substate == "staging" and (current.request_sha or current.job_handle))
                or current.substate
                not in {"staging", "launching", "executing", "collecting", "auditing"}
            ):
                return None
            if (
                self.update_research_attempt(
                    attempt.attempt_id,
                    attempt.epoch,
                    lease_generation=attempt.lease_generation,
                    substate="failed",
                    expected_substates=(attempt.substate,),
                )
                is None
            ):
                return None
            release()
            return self.update_run(
                run.model_copy(
                    update={
                        "phase": RunPhase.ABORTED,
                        "needs_human_gate": None,
                        "suggested_cli": None,
                        "status_reason": bound_redacted_research_text(reason, max_chars=1200),
                        "lease_expires_at": None,
                        "lease_owner_pid": None,
                        "finished_at": utc_now_iso(),
                    }
                ),
                preserve_newer_lease=False,
            )

    def cancel_research_attempt_in_store(
        self,
        *,
        lease_generation: int = 0,
        attempt_id: str,
        epoch: int,
        project_id: str,
        spec_id: str,
        owner: str | None,
        actor: str | None,
        staging_only: bool = False,
        settle: Callable[[], None] | None = None,
        reason: str,
    ) -> tuple[RunRecord, ResearchAttemptRecord] | None:
        """Atomically transition a confirmed-cancelled attempt to `cancelled` + `ABORTED`."""
        now = utc_now_iso()
        redacted_reason = bound_redacted_research_text(
            reason or "Cancelled by operator.", max_chars=1200
        )
        event_to_broadcast: RuntimeEvent | None = None
        subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[RuntimeEvent]]] = []

        with self._write_tx():
            att_row = self._conn.execute(
                "SELECT * FROM research_attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            if att_row is None or int(att_row["epoch"]) != int(epoch):
                return None
            run_id = str(att_row["run_id"])
            run = self.get_run(run_id)
            if run is None:
                return None
            if (
                run.spec_id != spec_id
                or att_row["spec_id"] != spec_id
                or att_row["project_id"] != project_id
                or att_row["lease_generation"] != lease_generation
            ):
                return None
            if staging_only and (
                att_row["substate"] != "staging"
                or att_row["request_sha"] is not None
                or att_row["job_handle"] is not None
            ):
                return None
            substate = str(att_row["substate"])
            if substate in {"decided", "closed"}:
                return None
            was_already_cancelled = substate == "cancelled"
            self._conn.execute(
                """
                UPDATE research_attempts
                SET substate = 'cancelled', lease_until = NULL, updated_at = ?
                WHERE attempt_id = ? AND epoch = ?
                """,
                (now, attempt_id, int(epoch)),
            )
            if settle is not None:
                settle()
            updated_run = self.update_run(
                run.model_copy(
                    update={
                        "phase": RunPhase.ABORTED,
                        "needs_human_gate": None,
                        "status_reason": redacted_reason,
                        "suggested_cli": None,
                        "lease_expires_at": None,
                        "lease_owner_pid": None,
                        "finished_at": run.finished_at or now,
                    }
                ),
                preserve_newer_lease=False,
            )
            refreshed_row = self._conn.execute(
                "SELECT * FROM research_attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            assert refreshed_row is not None
            att = self._row_to_research_attempt(refreshed_row)
            if not was_already_cancelled:
                event_to_broadcast = self._insert_event(
                    "research.decided",
                    _bound_redacted_excerpt(
                        f"Cancelled research attempt {attempt_id} for {spec_id}.", 400
                    ),
                    spec_id,
                    run_id,
                    {
                        "project_id": project_id,
                        "owner": redact_text(owner) if owner else None,
                        "spec_id": spec_id,
                        "run_id": run_id,
                        "attempt_id": attempt_id,
                        "epoch": int(epoch),
                        "revision": att.active_revision,
                        "action": "CANCEL",
                        "actor": redact_text(actor) if actor else None,
                        "reason": redacted_reason,
                    },
                )
                subscribers = list(self._subscribers)

        if event_to_broadcast is not None:
            self._broadcast_event(subscribers, event_to_broadcast)
        return updated_run, att

    # ------------------------------------------------------------------
    # Projection Query Support & Compatibility Shim
    # ------------------------------------------------------------------

    def fetch_spec_projection_bundle(
        self,
    ) -> tuple[dict[str, RunRecord], dict[str, int], dict[str, str], set[str]]:
        """Fetch latest runs, run counts, spec timestamps, and research IDs in 2 SQL queries."""
        latest_runs_by_spec: dict[str, RunRecord] = {}
        run_counts_by_spec: dict[str, int] = {}
        spec_updated_by_id: dict[str, str] = {}
        research_managed_ids: set[str] = set()
        with self._lock:
            run_rows = self._conn.execute(
                """
                SELECT r.*, agg.runs_count
                FROM (
                    SELECT
                        UPPER(spec_id) AS spec_key,
                        COUNT(*) AS runs_count,
                        MAX(rowid) AS latest_rowid
                    FROM runs
                    GROUP BY UPPER(spec_id)
                ) AS agg
                JOIN runs AS r ON r.rowid = agg.latest_rowid
                """
            ).fetchall()
            try:
                spec_rows = self._conn.execute(
                    """
                    SELECT id, updated_at, 0 AS is_research FROM specs_index
                    UNION ALL
                    SELECT DISTINCT UPPER(spec_id) AS id, '' AS updated_at, 1 AS is_research
                    FROM research_attempts
                    """
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc).lower():
                    raise
                spec_rows = self._conn.execute(
                    "SELECT id, updated_at, 0 AS is_research FROM specs_index"
                ).fetchall()

        for row in run_rows:
            run = self._row_to_run(row)
            spec_key = run.spec_id.strip().upper()
            latest_runs_by_spec[spec_key] = run
            run_counts_by_spec[spec_key] = int(row["runs_count"])
        for srow in spec_rows:
            sid = str(srow["id"]).strip().upper()
            if int(srow["is_research"]) == 1:
                if sid:
                    research_managed_ids.add(sid)
            else:
                spec_updated_by_id[sid] = str(srow["updated_at"])
        return latest_runs_by_spec, run_counts_by_spec, spec_updated_by_id, research_managed_ids

    def fetch_spec_projection_inputs(
        self,
    ) -> tuple[dict[str, RunRecord], dict[str, int], dict[str, str]]:
        """Fetch latest runs, run counts, and spec timestamps in two batch SQL queries."""
        latest_runs, run_counts, spec_updated, _research_ids = self.fetch_spec_projection_bundle()
        return latest_runs, run_counts, spec_updated

    @staticmethod
    def _project_review_gate_status(spec: SpecContract) -> SpecContract:
        """Project unapproved `READY` specs with `spec_review=True` to `REVIEW_REQUIRED`."""
        if (
            not spec.archived
            and spec.status == SpecStatus.READY
            and spec.spec_review
            and not spec.spec_approved
        ):
            return spec.model_copy(update={"status": SpecStatus.REVIEW_REQUIRED})
        return spec

    # ------------------------------------------------------------------
    # Event Ledger & Bounded Async SSE Pub/Sub Broker
    # ------------------------------------------------------------------

    def append_event(
        self,
        event_type: str,
        message: str,
        *,
        spec_id: str | None = None,
        run_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> RuntimeEvent:
        """Persist an event to SQLite and broadcast it to all live bounded SSE subscribers."""
        with self._write_tx():
            event = self._insert_event(event_type, message, spec_id, run_id, payload or {})
            subscribers = list(self._subscribers)
        self._broadcast_event(subscribers, event)
        return event

    def pause_run(self, run: RunRecord, payload: dict[str, Any]) -> RunRecord:
        """Commit the pause and its evidence together, then notify SSE readers."""
        if run.phase != RunPhase.NEEDS_HUMAN or not run.needs_human_gate:
            raise ValueError("Expected a gated pause")
        with self._write_tx():
            paused = self.update_run(run)
            event = self._insert_event(
                "run.needs_human",
                paused.status_reason or "",
                paused.spec_id,
                paused.id,
                {
                    **payload,
                    "gate": run.needs_human_gate.value,
                    "suggested_cli": paused.suggested_cli,
                    "pause_revision": paused.pause_revision,
                },
            )
            subscribers = list(self._subscribers)
        self._broadcast_event(subscribers, event)
        return paused

    def _insert_event(
        self,
        event_type: str,
        message: str,
        spec_id: str | None,
        run_id: str | None,
        payload: dict[str, Any],
    ) -> RuntimeEvent:
        """Insert inside the caller's transaction without exposing uncommitted events."""
        created_at = utc_now_iso()
        cursor = self._conn.execute(
            """
            INSERT INTO events (event_type, spec_id, run_id, message, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                event_type,
                spec_id,
                run_id,
                message,
                json.dumps(payload),
                created_at,
            ),
        )
        event_id = int(cursor.lastrowid or 0)
        return RuntimeEvent(
            id=event_id,
            event_type=event_type,
            spec_id=spec_id,
            run_id=run_id,
            message=message,
            payload=payload,
            created_at=created_at,
        )

    def list_events(self, *, since_id: int = 0, limit: int = 100) -> list[RuntimeEvent]:
        """List events strictly newer than `since_id` in ascending ID order."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM events
                WHERE id > ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (since_id, limit),
            ).fetchall()
        events = []
        for row in rows:
            try:
                events.append(
                    RuntimeEvent(
                        id=int(row["id"]),
                        event_type=row["event_type"],
                        spec_id=row["spec_id"],
                        run_id=row["run_id"],
                        message=row["message"],
                        payload=json.loads(row["payload_json"]),
                        created_at=row["created_at"],
                    )
                )
            except (ValueError, TypeError):
                events.append(
                    RuntimeEvent(
                        id=int(row["id"]),
                        event_type="daemon.error",
                        message="Invalid persisted event",
                        created_at=str(row["created_at"]),
                    )
                )
        return events

    def list_events_by_types(
        self,
        event_types: Sequence[str],
        *,
        run_ids: Sequence[str] | None = None,
        limit: int | None = None,
        chunk_size: int = BULK_QUERY_CHUNK_SIZE,
    ) -> list[RuntimeEvent]:
        """List events matching `event_types` (optionally scoped to `run_ids`), ascending."""
        if chunk_size <= 0:
            raise ValueError(f"chunk_size must be positive, got {chunk_size}")
        clean_types = _dedupe_non_empty(event_types)
        if not clean_types:
            return []
        if limit is not None and limit <= 0:
            return []
        clean_runs: list[str] | None = None
        if run_ids is not None:
            clean_runs = _dedupe_non_empty(run_ids)
            if not clean_runs:
                return []

        type_placeholders = ",".join("?" for _ in clean_types)
        rows: list[sqlite3.Row] = []
        with self._lock:
            if clean_runs is None:
                params: list[Any] = list(clean_types)
                limit_clause = ""
                if limit is not None:
                    limit_clause = " LIMIT ?"
                    params.append(int(limit))
                sql = (
                    f"SELECT * FROM events WHERE event_type IN ({type_placeholders}) "
                    f"ORDER BY id ASC{limit_clause}"
                )
                rows = self._conn.execute(sql, params).fetchall()
            else:
                single_chunk = len(clean_runs) <= chunk_size
                for idx in range(0, len(clean_runs), chunk_size):
                    chunk = clean_runs[idx : idx + chunk_size]
                    run_placeholders = ",".join("?" for _ in chunk)
                    params = [*clean_types, *chunk]
                    limit_clause = ""
                    if limit is not None and single_chunk:
                        limit_clause = " LIMIT ?"
                        params.append(int(limit))
                    sql = (
                        f"SELECT * FROM events "
                        f"WHERE event_type IN ({type_placeholders}) "
                        f"AND run_id IN ({run_placeholders}) "
                        f"ORDER BY id ASC{limit_clause}"
                    )
                    rows.extend(self._conn.execute(sql, params).fetchall())

        events: list[RuntimeEvent] = []
        for row in rows:
            try:
                parsed_payload = json.loads(row["payload_json"])
                if not isinstance(parsed_payload, dict):
                    parsed_payload = {}
                events.append(
                    RuntimeEvent(
                        id=int(row["id"]),
                        event_type=row["event_type"],
                        spec_id=row["spec_id"],
                        run_id=row["run_id"],
                        message=row["message"],
                        payload=parsed_payload,
                        created_at=row["created_at"],
                    )
                )
            except (ValueError, TypeError):
                continue

        if clean_runs is not None and len(clean_runs) > chunk_size:
            events.sort(key=lambda item: item.id)
        if limit is not None:
            events = events[: int(limit)]
        return events

    def latest_event_id(self) -> int:
        """Return the highest event ID currently persisted, or 0 if empty."""
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM events").fetchone()
        return int(row["max_id"]) if row else 0

    @asynccontextmanager
    async def subscribe(
        self, *, maxsize: int = SSE_QUEUE_MAXSIZE
    ) -> AsyncIterator[asyncio.Queue[RuntimeEvent]]:
        """Register a bounded async queue (`maxsize=256`) for live `RuntimeEvent` broadcasts."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[RuntimeEvent] = asyncio.Queue(maxsize=maxsize)
        entry = (loop, queue)
        with self._lock:
            self._subscribers.add(entry)
        try:
            yield queue
        finally:
            with self._lock:
                self._subscribers.discard(entry)


def _check_backup_alias(
    source_raw: Path,
    source_resolved: Path,
    dest_raw: Path,
) -> None:
    """Reject destinations aliasing `source_db` or its `-wal`/`-shm` sidecars."""
    forbidden_resolved = {
        source_resolved,
        Path(f"{source_resolved}-wal"),
        Path(f"{source_resolved}-shm"),
    }
    dest_resolved = dest_raw.parent.resolve(strict=False) / dest_raw.name
    if dest_resolved in forbidden_resolved:
        raise ValueError(
            f"Backup destination {dest_raw} aliases source database or its sidecar files."
        )
    if os.path.lexists(dest_raw) and not dest_raw.is_symlink():
        for candidate in (
            source_raw,
            Path(f"{source_raw}-wal"),
            Path(f"{source_raw}-shm"),
        ):
            if candidate.exists():
                with suppress(OSError):
                    if os.path.samefile(dest_raw, candidate):
                        raise ValueError(
                            f"Backup destination {dest_raw} aliases source database "
                            f"file {candidate}."
                        )


def backup_runtime_db(
    source_db: Path,
    dest_path: Path,
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Create a crash-consistent, integrity-verified WAL-safe backup from a `mode=ro` connection.

    Guards against symlinked sources/destinations, non-regular files, `-wal`/`-shm` sidecar
    targets, source-aliasing destinations, and occupied destinations unless `overwrite=True`.
    """
    src = Path(source_db).expanduser()
    dst = Path(dest_path).expanduser()

    if src.is_symlink():
        raise ValueError(f"Refusing to back up symlinked source database: {src}")
    try:
        src_stat = os.lstat(src)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"Source database not found: {src}") from exc
    if not stat.S_ISREG(src_stat.st_mode):
        raise ValueError(f"Source database is not a regular file: {src}")
    source_resolved = src.resolve(strict=True)

    dst_name_lower = dst.name.lower()
    if not dst.name or dst.name in {".", ".."}:
        raise ValueError(f"Invalid backup destination path: {dst}")
    if dst_name_lower.endswith(("-wal", "-shm")):
        raise ValueError(f"Refusing to write backup to a SQLite -wal/-shm sidecar path: {dst}")
    if dst.is_symlink():
        raise ValueError(f"Refusing to write backup to symlink destination: {dst}")
    if os.path.lexists(dst):
        dst_stat = os.lstat(dst)
        if not stat.S_ISREG(dst_stat.st_mode):
            raise ValueError(f"Backup destination exists and is not a regular file: {dst}")

    _check_backup_alias(src, source_resolved, dst)

    if os.path.lexists(dst) and not overwrite:
        raise FileExistsError(
            f"Backup destination already exists: {dst} (pass overwrite=True / --overwrite)."
        )

    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink():
        raise ValueError(f"Refusing to write backup to symlink destination: {dst}")
    _check_backup_alias(src, source_resolved, dst)

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dst.name}.",
        suffix=".backup.tmp",
        dir=str(dst.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)

    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_uri = f"{source_resolved.as_uri()}?mode=ro"
        src_conn = sqlite3.connect(src_uri, uri=True, timeout=5.0)
        src_conn.execute("PRAGMA busy_timeout=5000;")
        src_conn.execute("PRAGMA query_only=ON;")

        dst_conn = sqlite3.connect(str(tmp_path), timeout=5.0)
        src_conn.backup(dst_conn)
        src_conn.close()
        src_conn = None

        rows = dst_conn.execute("PRAGMA integrity_check;").fetchall()
        integrity_ok = len(rows) == 1 and str(rows[0][0]).strip().lower() == "ok"
        if not integrity_ok:
            details = "; ".join(str(r[0]) for r in rows) or "empty integrity_check result"
            raise sqlite3.DatabaseError(f"Backup PRAGMA integrity_check failed: {details}")

        dst_conn.close()
        dst_conn = None

        with open(tmp_path, "rb") as fh:
            os.fsync(fh.fileno())

        if dst.is_symlink():
            raise ValueError(f"Refusing to write backup to symlink destination: {dst}")
        if not overwrite and os.path.lexists(dst):
            raise FileExistsError(
                f"Backup destination already exists: {dst} (pass overwrite=True / --overwrite)."
            )

        for suffix in ("-wal", "-shm", "-journal"):
            if os.path.lexists(f"{dst}{suffix}"):
                raise ValueError(f"Refusing backup with existing SQLite sidecar: {dst}{suffix}")
        os.replace(tmp_path, dst)
    except BaseException:
        if src_conn is not None:
            with suppress(Exception):
                src_conn.close()
        if dst_conn is not None:
            with suppress(Exception):
                dst_conn.close()
        for leftover in (tmp_path, Path(f"{tmp_path}-wal"), Path(f"{tmp_path}-shm")):
            with suppress(OSError):
                leftover.unlink(missing_ok=True)
        raise

    return {
        "source_path": str(source_resolved),
        "backup_path": str(dst.resolve()),
        "size_bytes": dst.stat().st_size,
        "integrity_ok": True,
        "created_at": utc_now_iso(),
    }
