"""SQLite WAL schema, idempotent migrations, and base connection lifecycle."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Self

from forgecruise.models import HandoffState, RuntimeEvent

_ACTIVE_HANDOFF_STATES: frozenset[HandoffState] = frozenset(
    {
        HandoffState.CLAIMING,
        HandoffState.RUNNING,
        HandoffState.CONVERGING,
        HandoffState.READY_FOR_CONVERGE,
    }
)


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _pick_newer_iso(first: str | None, second: str | None) -> str | None:
    if not first:
        return second
    if not second:
        return first
    first_dt = _parse_iso_utc(first)
    second_dt = _parse_iso_utc(second)
    if first_dt is not None and second_dt is not None:
        return second if second_dt > first_dt else first
    return second if second > first else first


SCHEMA_SQL = """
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
    owner TEXT,
    reviewers_json TEXT NOT NULL DEFAULT '[]',
    dispatch_mode TEXT NOT NULL DEFAULT 'any',
    coding_timeout_sec INTEGER,
    review_timeout_sec INTEGER,
    max_coding_continuations INTEGER,
    file_path TEXT NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0,
    body_markdown TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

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
    diff_stats_json TEXT NOT NULL DEFAULT '[]',
    evidence_brief_json TEXT,
    structural_diff_json TEXT,
    coding_ms INTEGER NOT NULL DEFAULT 0,
    review_ms INTEGER NOT NULL DEFAULT 0,
    autofix_ms INTEGER NOT NULL DEFAULT 0,
    verify_ms INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_spec_id ON runs(spec_id, started_at);
CREATE INDEX IF NOT EXISTS idx_runs_phase ON runs(phase);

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
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_steps_run_seq ON timeline_steps(run_id, seq);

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
    poc_status TEXT,
    poc_test_excerpt TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_findings_run_round ON review_findings(run_id, round_num);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    spec_id TEXT,
    run_id TEXT,
    message TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS local_prs (
    number INTEGER PRIMARY KEY AUTOINCREMENT,
    spec_id TEXT NOT NULL,
    branch_name TEXT NOT NULL UNIQUE,
    target_branch TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    state TEXT NOT NULL,
    approved INTEGER NOT NULL DEFAULT 0,
    approver TEXT,
    checks_status TEXT NOT NULL DEFAULT 'passed',
    checks_summary TEXT NOT NULL DEFAULT '',
    merge_sha TEXT,
    comments_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS local_commit_statuses (
    sha TEXT NOT NULL,
    context TEXT NOT NULL,
    state TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    target_url TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (sha, context)
);
"""


class _StoreBase:
    """Thread-safe single-writer SQLite WAL connection base and schema initializer."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[RuntimeEvent]]] = (
            set()
        )
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._configure_connection()
        self._init_schema()

    def _configure_connection(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(SCHEMA_SQL)
            rows = self._conn.execute("PRAGMA table_info(specs_index)").fetchall()
            existing_cols = {str(row["name"]) for row in rows}
            if "owner" not in existing_cols:
                self._conn.execute("ALTER TABLE specs_index ADD COLUMN owner TEXT")
            if "reviewers_json" not in existing_cols:
                self._conn.execute(
                    "ALTER TABLE specs_index ADD COLUMN reviewers_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "dispatch_mode" not in existing_cols:
                self._conn.execute(
                    "ALTER TABLE specs_index ADD COLUMN dispatch_mode TEXT NOT NULL DEFAULT 'any'"
                )
            if "base_branch" not in existing_cols:
                self._conn.execute("ALTER TABLE specs_index ADD COLUMN base_branch TEXT")
            if "promote_from" not in existing_cols:
                self._conn.execute("ALTER TABLE specs_index ADD COLUMN promote_from TEXT")
            if "wait_for_branch_specs" not in existing_cols:
                self._conn.execute(
                    "ALTER TABLE specs_index ADD COLUMN "
                    "wait_for_branch_specs INTEGER NOT NULL DEFAULT 1"
                )
            if "merge_strategy" not in existing_cols:
                self._conn.execute("ALTER TABLE specs_index ADD COLUMN merge_strategy TEXT")
            if "integration_review" not in existing_cols:
                self._conn.execute(
                    "ALTER TABLE specs_index ADD COLUMN "
                    "integration_review INTEGER NOT NULL DEFAULT 1"
                )
            if "base_sync_strategy" not in existing_cols:
                self._conn.execute(
                    "ALTER TABLE specs_index ADD COLUMN "
                    "base_sync_strategy TEXT NOT NULL DEFAULT 'trial_merge'"
                )
            if "coding_timeout_sec" not in existing_cols:
                self._conn.execute("ALTER TABLE specs_index ADD COLUMN coding_timeout_sec INTEGER")
            if "review_timeout_sec" not in existing_cols:
                self._conn.execute("ALTER TABLE specs_index ADD COLUMN review_timeout_sec INTEGER")
            if "max_coding_continuations" not in existing_cols:
                self._conn.execute(
                    "ALTER TABLE specs_index ADD COLUMN max_coding_continuations INTEGER"
                )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_specs_index_owner ON specs_index(owner)"
            )
            finding_rows = self._conn.execute("PRAGMA table_info(review_findings)").fetchall()
            existing_finding_cols = {str(row["name"]) for row in finding_rows}
            if "evidence_trace" not in existing_finding_cols:
                self._conn.execute(
                    "ALTER TABLE review_findings ADD COLUMN evidence_trace TEXT NOT NULL DEFAULT ''"
                )
            if "spec_clause" not in existing_finding_cols:
                self._conn.execute("ALTER TABLE review_findings ADD COLUMN spec_clause TEXT")
            if "origin_finding_id" not in existing_finding_cols:
                self._conn.execute("ALTER TABLE review_findings ADD COLUMN origin_finding_id TEXT")
            if "original_severity" not in existing_finding_cols:
                self._conn.execute("ALTER TABLE review_findings ADD COLUMN original_severity TEXT")
            if "disposition" not in existing_finding_cols:
                self._conn.execute(
                    "ALTER TABLE review_findings ADD COLUMN "
                    "disposition TEXT NOT NULL DEFAULT 'active'"
                )
            if "disposition_reason" not in existing_finding_cols:
                self._conn.execute(
                    "ALTER TABLE review_findings ADD COLUMN "
                    "disposition_reason TEXT NOT NULL DEFAULT ''"
                )
            if "poc_status" not in existing_finding_cols:
                self._conn.execute("ALTER TABLE review_findings ADD COLUMN poc_status TEXT")
            if "poc_test_excerpt" not in existing_finding_cols:
                self._conn.execute(
                    "ALTER TABLE review_findings ADD COLUMN "
                    "poc_test_excerpt TEXT NOT NULL DEFAULT ''"
                )
            run_rows = self._conn.execute("PRAGMA table_info(runs)").fetchall()
            existing_run_cols = {str(row["name"]) for row in run_rows}
            if "stage" not in existing_run_cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN stage TEXT NOT NULL DEFAULT 'full'")
            if "executor_host" not in existing_run_cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN executor_host TEXT")
            if "ade_provider" not in existing_run_cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN ade_provider TEXT")
            if "ade_workspace_ref" not in existing_run_cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN ade_workspace_ref TEXT")
            if "coding_session_ref" not in existing_run_cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN coding_session_ref TEXT")
            if "diff_stats_json" not in existing_run_cols:
                self._conn.execute(
                    "ALTER TABLE runs ADD COLUMN diff_stats_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "evidence_brief_json" not in existing_run_cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN evidence_brief_json TEXT")
            if "structural_diff_json" not in existing_run_cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN structural_diff_json TEXT")

    def journal_mode(self) -> str:
        """Return active SQLite journal mode (expected `'wal'`)."""
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()
