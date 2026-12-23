"""Single-writer SQLite (WAL) runtime store, event ledger, and async SSE pub/sub broker."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from forgecruise.models import (
    BaseSyncStrategy,
    CheckStatus,
    DispatchMode,
    EvidenceBrief,
    FileDiffStat,
    FindingDisposition,
    FindingSeverity,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    MergeStrategy,
    NeedsHumanGate,
    PullRequestInfo,
    PullRequestState,
    ReviewFinding,
    RunDetail,
    RunPhase,
    RunRecord,
    RunStage,
    RuntimeEvent,
    SpecContract,
    SpecKind,
    SpecStatus,
    SpecView,
    StepKind,
    StepStatus,
    TimelineStep,
    utc_now_iso,
)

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


class RuntimeStore:
    """Thread-safe single-writer SQLite WAL runtime store with async SSE event broker."""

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
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO specs_index (
                    id, slug, title, kind, status, target_branch,
                    base_branch, promote_from, wait_for_branch_specs,
                    merge_strategy, integration_review, base_sync_strategy,
                    spec_review, spec_approved, depends_on_json,
                    allowed_paths_json, authorized_protected_paths_json,
                    verify_cmd, owner, reviewers_json, dispatch_mode,
                    coding_timeout_sec, review_timeout_sec, max_coding_continuations,
                    file_path, archived, body_markdown, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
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
                    owner=excluded.owner,
                    reviewers_json=excluded.reviewers_json,
                    dispatch_mode=excluded.dispatch_mode,
                    coding_timeout_sec=excluded.coding_timeout_sec,
                    review_timeout_sec=excluded.review_timeout_sec,
                    max_coding_continuations=excluded.max_coding_continuations,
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
                    spec.owner,
                    json.dumps(spec.reviewers),
                    spec.dispatch_mode.value,
                    spec.coding_timeout_sec,
                    spec.review_timeout_sec,
                    spec.max_coding_continuations,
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
        with self._lock, self._conn:
            if keep_ids:
                placeholders = ",".join("?" for _ in keep_ids)
                self._conn.execute(
                    f"DELETE FROM specs_index WHERE id NOT IN ({placeholders})",
                    keep_ids,
                )
            else:
                self._conn.execute("DELETE FROM specs_index")

            for spec in specs:
                self._conn.execute(
                    """
                    INSERT INTO specs_index (
                        id, slug, title, kind, status, target_branch,
                        base_branch, promote_from, wait_for_branch_specs,
                        merge_strategy, integration_review, base_sync_strategy,
                        spec_review, spec_approved, depends_on_json,
                        allowed_paths_json, authorized_protected_paths_json,
                        verify_cmd, owner, reviewers_json, dispatch_mode,
                        coding_timeout_sec, review_timeout_sec, max_coding_continuations,
                        file_path, archived, body_markdown, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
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
                        owner=excluded.owner,
                        reviewers_json=excluded.reviewers_json,
                        dispatch_mode=excluded.dispatch_mode,
                        coding_timeout_sec=excluded.coding_timeout_sec,
                        review_timeout_sec=excluded.review_timeout_sec,
                        max_coding_continuations=excluded.max_coding_continuations,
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
                        OR specs_index.owner IS NOT excluded.owner
                        OR specs_index.reviewers_json IS NOT excluded.reviewers_json
                        OR specs_index.dispatch_mode IS NOT excluded.dispatch_mode
                        OR specs_index.coding_timeout_sec IS NOT excluded.coding_timeout_sec
                        OR specs_index.review_timeout_sec IS NOT excluded.review_timeout_sec
                        OR specs_index.max_coding_continuations
                            IS NOT excluded.max_coding_continuations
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
                        spec.owner,
                        json.dumps(spec.reviewers),
                        spec.dispatch_mode.value,
                        spec.coding_timeout_sec,
                        spec.review_timeout_sec,
                        spec.max_coding_continuations,
                        spec.file_path,
                        int(spec.archived),
                        spec.body_markdown,
                        now,
                    ),
                )

    @staticmethod
    def _row_to_spec(row: sqlite3.Row) -> SpecContract:
        raw_strategy = row["merge_strategy"]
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
            owner=row["owner"],
            reviewers=json.loads(row["reviewers_json"] or "[]"),
            dispatch_mode=DispatchMode(row["dispatch_mode"] or DispatchMode.ANY.value),
            coding_timeout_sec=row["coding_timeout_sec"],
            review_timeout_sec=row["review_timeout_sec"],
            max_coding_continuations=row["max_coding_continuations"],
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
    # Runs, Timeline Steps & Review Findings
    # ------------------------------------------------------------------

    def next_run_id(self) -> str:
        """Generate the next sequential human-readable run identifier (`run-001`, ...)."""
        with self._lock:
            rows = self._conn.execute("SELECT id FROM runs").fetchall()
        max_num = 0
        for row in rows:
            raw_id = str(row["id"])
            if raw_id.startswith("run-") and raw_id[4:].isdigit():
                max_num = max(max_num, int(raw_id[4:]))
        return f"run-{max_num + 1:03d}"

    def _insert_run_row(self, run: RunRecord) -> None:
        """Insert a `RunRecord` row into `runs` within an active lock/transaction."""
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
                started_at, updated_at, finished_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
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
                run.started_at,
                run.updated_at,
                run.finished_at,
            ),
        )

    def create_run(self, run: RunRecord) -> RunRecord:
        """Insert a new `RunRecord` row into `runs`."""
        with self._lock, self._conn:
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
    ) -> RunRecord | None:
        """Atomically claim `spec_id`, allocate `run-NNN`, and insert the new `RunRecord`.

        Returns `None` if the latest run for `spec_id` is currently transient (active) or
        paused at `RunPhase.NEEDS_HUMAN`. Uses an explicit `BEGIN IMMEDIATE` transaction
        so concurrent dispatchers can never collide on `run-NNN` IDs or double-dispatch.
        """
        normalized_spec_id = spec_id.strip().upper()
        with self._lock:
            started_tx = False
            if not self._conn.in_transaction:
                self._conn.execute("BEGIN IMMEDIATE")
                started_tx = True
            try:
                latest_row = self._conn.execute(
                    "SELECT phase FROM runs WHERE spec_id = ? ORDER BY rowid DESC LIMIT 1",
                    (normalized_spec_id,),
                ).fetchone()
                if latest_row is not None:
                    latest_phase = RunPhase(latest_row["phase"])
                    if latest_phase.is_transient or latest_phase == RunPhase.NEEDS_HUMAN:
                        if started_tx and self._conn.in_transaction:
                            self._conn.rollback()
                        return None

                rows = self._conn.execute("SELECT id FROM runs").fetchall()
                max_num = 0
                for row in rows:
                    raw_id = str(row["id"])
                    if raw_id.startswith("run-") and raw_id[4:].isdigit():
                        max_num = max(max_num, int(raw_id[4:]))
                run_id = f"run-{max_num + 1:03d}"

                now = utc_now_iso()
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
                    started_at=now,
                    updated_at=now,
                )
                self._insert_run_row(run)
                if started_tx:
                    self._conn.commit()
                return run
            except Exception:
                if started_tx and self._conn.in_transaction:
                    self._conn.rollback()
                raise

    def update_run(self, run: RunRecord) -> RunRecord:
        """Persist updates to an existing `RunRecord`."""
        updated = run.model_copy(update={"updated_at": utc_now_iso()})
        with self._lock, self._conn:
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
                    updated.updated_at,
                    updated.finished_at,
                    updated.id,
                ),
            )
        return updated

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> RunRecord:
        gate_raw = row["needs_human_gate"]
        stage_raw = row["stage"]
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
        phases: list[RunPhase] | None = None,
        limit: int | None = None,
    ) -> list[RunRecord]:
        """List runs newest-first, optionally filtered by `spec_id`, `phases`, or `limit`."""
        if limit is not None and limit <= 0:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if spec_id is not None:
            clauses.append("spec_id = ?")
            params.append(spec_id.strip().upper())
        if phases:
            placeholders = ",".join("?" for _ in phases)
            clauses.append(f"phase IN ({placeholders})")
            params.extend(phase.value for phase in phases)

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
        """Append an ordered timeline step to `run_id`."""
        with self._lock, self._conn:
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
                    lessons_injected_json, started_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                ),
            )
        return step

    def update_step(self, step: TimelineStep) -> TimelineStep:
        """Update status, timing, and excerpts of an existing timeline step."""
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE timeline_steps SET
                    status=?,
                    summary=?,
                    duration_ms=?,
                    output_excerpt=?,
                    diff_excerpt=?,
                    lessons_injected_json=?,
                    finished_at=?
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
                    step.id,
                ),
            )
        return step

    @staticmethod
    def _row_to_step(row: sqlite3.Row) -> TimelineStep:
        return TimelineStep(
            id=row["id"],
            run_id=row["run_id"],
            round_num=int(row["round_num"]),
            kind=StepKind(row["kind"]),
            status=StepStatus(row["status"]),
            summary=row["summary"],
            duration_ms=int(row["duration_ms"]),
            output_excerpt=row["output_excerpt"],
            diff_excerpt=row["diff_excerpt"],
            lessons_injected=json.loads(row["lessons_injected_json"]),
            started_at=row["started_at"],
            finished_at=row["finished_at"],
        )

    def list_steps(self, run_id: str) -> list[TimelineStep]:
        """List timeline steps for `run_id` in execution sequence order."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM timeline_steps WHERE run_id = ? ORDER BY seq ASC",
                (run_id,),
            ).fetchall()
        return [self._row_to_step(row) for row in rows]

    def add_findings(self, findings: list[ReviewFinding]) -> None:
        """Persist a batch of `ReviewFinding` rows."""
        if not findings:
            return
        with self._lock, self._conn:
            self._conn.executemany(
                """
                INSERT OR REPLACE INTO review_findings (
                    id, run_id, round_num, severity, category,
                    file_path, line, title, detail,
                    evidence_trace, spec_clause, origin_finding_id,
                    original_severity, disposition, disposition_reason,
                    poc_status, poc_test_excerpt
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
                        item.poc_status,
                        item.poc_test_excerpt,
                    )
                    for item in findings
                ],
            )

    @staticmethod
    def _row_to_finding(row: sqlite3.Row) -> ReviewFinding:
        raw_orig_severity = row["original_severity"]
        raw_disposition = row["disposition"]
        return ReviewFinding(
            id=row["id"],
            run_id=row["run_id"],
            round_num=int(row["round_num"]),
            severity=FindingSeverity(row["severity"]),
            category=row["category"],
            file_path=row["file_path"],
            line=row["line"],
            title=row["title"],
            detail=row["detail"],
            evidence_trace=row["evidence_trace"] or "",
            spec_clause=row["spec_clause"],
            origin_finding_id=row["origin_finding_id"],
            original_severity=(FindingSeverity(raw_orig_severity) if raw_orig_severity else None),
            disposition=(
                FindingDisposition(raw_disposition)
                if raw_disposition
                else FindingDisposition.ACTIVE
            ),
            disposition_reason=row["disposition_reason"] or "",
            poc_status=row["poc_status"],
            poc_test_excerpt=row["poc_test_excerpt"] or "",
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

    def save_run_evidence(
        self,
        run_id: str,
        *,
        diff_stats: list[FileDiffStat] | None = None,
        evidence_brief: EvidenceBrief | None = None,
    ) -> None:
        """Persist deterministic `diff_stats` and/or `evidence_brief` snapshots on a run."""
        updates: list[str] = []
        params: list[Any] = []
        if diff_stats is not None:
            updates.append("diff_stats_json=?")
            params.append(json.dumps([item.model_dump(mode="json") for item in diff_stats]))
        if evidence_brief is not None:
            updates.append("evidence_brief_json=?")
            params.append(evidence_brief.model_dump_json())
        if not updates:
            return
        updates.append("updated_at=?")
        params.append(utc_now_iso())
        params.append(run_id)
        with self._lock, self._conn:
            self._conn.execute(
                f"UPDATE runs SET {', '.join(updates)} WHERE id=?",
                params,
            )

    def get_run_detail(self, run_id: str) -> RunDetail | None:
        """Load a `RunDetail` including ordered steps, findings, diff stats, and evidence brief."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        run = self._row_to_run(row)
        steps = self.list_steps(run_id)
        findings = self.list_findings(run_id)

        raw_diff_stats = row["diff_stats_json"]
        diff_stats: list[FileDiffStat] = []
        if raw_diff_stats:
            try:
                parsed_stats = json.loads(raw_diff_stats)
                if isinstance(parsed_stats, list):
                    diff_stats = [FileDiffStat.model_validate(item) for item in parsed_stats]
            except (json.JSONDecodeError, ValueError):
                diff_stats = []

        raw_brief = row["evidence_brief_json"]
        evidence_brief: EvidenceBrief | None = None
        if raw_brief:
            try:
                evidence_brief = EvidenceBrief.model_validate_json(raw_brief)
            except ValueError:
                evidence_brief = None

        return RunDetail(
            **run.model_dump(),
            steps=steps,
            findings=findings,
            diff_stats=diff_stats,
            evidence_brief=evidence_brief,
        )

    # ------------------------------------------------------------------
    # Enriched SpecView Projection
    # ------------------------------------------------------------------

    def build_spec_views(
        self,
        specs: list[SpecContract],
        *,
        cli_project_flag: str = "",
        default_branch: str | None = None,
        handoff_envelopes: dict[str, HandoffEnvelope] | None = None,
        include_body: bool = True,
    ) -> list[SpecView]:
        """Join `specs` with dependency edges, local runs, and remote `fc/state` envelopes."""
        if not specs:
            return []

        envelope_map: dict[str, HandoffEnvelope] = {}
        if handoff_envelopes:
            for key, env in handoff_envelopes.items():
                envelope_map[key.strip().upper()] = env

        latest_runs_by_spec: dict[str, RunRecord] = {}
        run_counts_by_spec: dict[str, int] = {}
        spec_updated_by_id: dict[str, str] = {}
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
            spec_ts_rows = self._conn.execute("SELECT id, updated_at FROM specs_index").fetchall()

        for row in run_rows:
            run = self._row_to_run(row)
            spec_key = run.spec_id.strip().upper()
            latest_runs_by_spec[spec_key] = run
            run_counts_by_spec[spec_key] = int(row["runs_count"])
        for ts_row in spec_ts_rows:
            spec_updated_by_id[str(ts_row["id"]).strip().upper()] = str(ts_row["updated_at"])

        by_id = {spec.id: spec for spec in specs}
        dependents_map: dict[str, list[str]] = {spec.id: [] for spec in specs}
        promos_by_source: dict[str, list[SpecContract]] = {}
        members_by_branch: dict[str, list[SpecContract]] = {}
        for spec in specs:
            for dep_id in spec.depends_on:
                if dep_id in dependents_map:
                    dependents_map[dep_id].append(spec.id)
            if spec.status != SpecStatus.CLOSED:
                members_by_branch.setdefault(spec.target_branch, []).append(spec)
                if spec.is_promotion and spec.promote_from is not None:
                    promos_by_source.setdefault(spec.promote_from, []).append(spec)

        def _match_promotion(item: SpecContract) -> SpecContract | None:
            candidates = [
                promo
                for promo in promos_by_source.get(item.target_branch, [])
                if promo.id != item.id
            ]
            if not candidates:
                return None
            if len(candidates) == 1:
                return candidates[0]

            active_candidates = [
                promo
                for promo in candidates
                if not promo.archived and promo.status != SpecStatus.MERGED
            ]
            merged_candidates = [promo for promo in candidates if promo.status == SpecStatus.MERGED]
            if item.status == SpecStatus.MERGED:
                for promo in merged_candidates:
                    if item.id in promo.depends_on:
                        return promo
                for promo in active_candidates:
                    if item.id in promo.depends_on:
                        return promo
                if active_candidates:
                    return active_candidates[-1]
                if merged_candidates:
                    return merged_candidates[-1]
            else:
                for promo in active_candidates:
                    if item.id in promo.depends_on:
                        return promo
                if active_candidates:
                    return active_candidates[-1]
            return candidates[-1]

        def _has_landed_on_default(item: SpecContract, visited: set[str] | None = None) -> bool:
            if item.status != SpecStatus.MERGED:
                return False
            if default_branch is not None and item.target_branch == default_branch:
                return True
            seen = set(visited) if visited is not None else set()
            if item.id in seen:
                return False
            seen.add(item.id)
            promo = _match_promotion(item)
            if promo is None or promo.status != SpecStatus.MERGED:
                return False
            if default_branch is None:
                return True
            return _has_landed_on_default(promo, seen)

        views: list[SpecView] = []
        for spec in specs:
            spec_key = spec.id.strip().upper()
            latest_run = latest_runs_by_spec.get(spec_key)
            runs_count = run_counts_by_spec.get(spec_key, 0)
            unmet = [
                dep_id
                for dep_id in spec.depends_on
                if dep_id not in by_id or by_id[dep_id].status != SpecStatus.MERGED
            ]

            branch_member_ids: list[str] = []
            branch_merged_count = 0
            branch_total_count = 0
            pending_branch_specs: list[str] = []
            if spec.is_promotion and spec.promote_from is not None:
                members = sorted(
                    (
                        member
                        for member in members_by_branch.get(spec.promote_from, [])
                        if member.id != spec.id
                    ),
                    key=lambda member: member.id,
                )
                branch_member_ids = [member.id for member in members]
                branch_total_count = len(members)
                branch_merged_count = sum(
                    1 for member in members if member.status == SpecStatus.MERGED
                )
                pending_branch_specs = [
                    member.id for member in members if member.status != SpecStatus.MERGED
                ]
                if spec.wait_for_branch_specs:
                    for pending_id in pending_branch_specs:
                        if pending_id not in unmet:
                            unmet.append(pending_id)

            matching_promo = _match_promotion(spec)
            promotion_spec_id = matching_promo.id if matching_promo is not None else None
            envelope = envelope_map.get(spec.id.upper())

            # Project transient runtime status from SQLite and remote `fc/state` without
            # mutating `spec.md` on disk
            use_handoff = False
            if spec.archived or spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED}:
                effective_status = spec.status
            else:
                local_has_projection = latest_run is not None and (
                    latest_run.phase.is_transient or latest_run.phase == RunPhase.NEEDS_HUMAN
                )
                if envelope is not None:
                    if not local_has_projection:
                        use_handoff = True
                    else:
                        assert latest_run is not None
                        run_dt = _parse_iso_utc(latest_run.updated_at)
                        env_dt = _parse_iso_utc(envelope.updated_at)
                        if run_dt is not None and env_dt is not None:
                            use_handoff = env_dt > run_dt
                        else:
                            use_handoff = envelope.updated_at > latest_run.updated_at

                if use_handoff and envelope is not None:
                    if envelope.state in _ACTIVE_HANDOFF_STATES:
                        effective_status = SpecStatus.ACTIVE
                    elif envelope.state == HandoffState.NEEDS_HUMAN:
                        effective_status = SpecStatus.NEEDS_HUMAN
                    else:
                        effective_status = spec.status
                elif latest_run is not None and latest_run.phase.is_transient:
                    effective_status = SpecStatus.ACTIVE
                elif latest_run is not None and latest_run.phase == RunPhase.NEEDS_HUMAN:
                    effective_status = SpecStatus.NEEDS_HUMAN
                else:
                    effective_status = spec.status

            landed_on_default_branch = (
                effective_status == SpecStatus.MERGED and _has_landed_on_default(spec)
            )

            active_gate: NeedsHumanGate | None = None
            gate_reason = ""
            suggested_cli: str | None = None
            handoff_stage: HandoffStage | None = None
            handoff_state: HandoffState | None = None
            executor_host: str | None = None
            dispatch_error_excerpt: str | None = None
            projected_handoff: HandoffEnvelope | None = None
            pr_number = latest_run.pr_number if latest_run else None
            pr_url = latest_run.pr_url if latest_run else None
            autofix_round = latest_run.autofix_round if latest_run else 0

            if use_handoff and envelope is not None:
                handoff_stage = envelope.stage
                handoff_state = envelope.state
                executor_host = envelope.executor_host
                dispatch_error_excerpt = envelope.error_excerpt or None
                projected_handoff = envelope
                pr_number = envelope.pr_number
                pr_url = envelope.pr_url
                autofix_round = envelope.dispatch_rounds

            if effective_status == SpecStatus.REVIEW_REQUIRED:
                active_gate = NeedsHumanGate.SPEC_REVIEW_REQUIRED
                gate_reason = "Spec contract requires human approval before autonomous dispatch."
                suggested_cli = f"forgecruise spec approve {spec.id}{cli_project_flag}"
            elif effective_status == SpecStatus.NEEDS_HUMAN:
                if (
                    use_handoff
                    and envelope is not None
                    and envelope.state == HandoffState.NEEDS_HUMAN
                ):
                    active_gate = envelope.gate
                    gate_reason = envelope.reason
                    if active_gate == NeedsHumanGate.AWAITING_PR_APPROVAL:
                        suggested_cli = f"forgecruise pr approve {spec.id}{cli_project_flag}"
                    elif active_gate == NeedsHumanGate.SPEC_REVIEW_REQUIRED:
                        suggested_cli = f"forgecruise spec approve {spec.id}{cli_project_flag}"
                    else:
                        suggested_cli = f"forgecruise run retry {spec.id}{cli_project_flag}"
                elif latest_run is not None:
                    active_gate = latest_run.needs_human_gate
                    gate_reason = latest_run.status_reason
                    suggested_cli = latest_run.suggested_cli
            elif effective_status == SpecStatus.DRAFT:
                suggested_cli = f"forgecruise spec ready {spec.id}{cli_project_flag}"
            elif effective_status == SpecStatus.READY and not unmet:
                suggested_cli = f"forgecruise run once --spec {spec.id}{cli_project_flag}"

            effective_updated_at = spec_updated_by_id.get(spec_key)
            if latest_run is not None:
                effective_updated_at = _pick_newer_iso(effective_updated_at, latest_run.updated_at)
            if use_handoff and envelope is not None:
                effective_updated_at = _pick_newer_iso(effective_updated_at, envelope.updated_at)

            base_payload = spec.model_dump()
            base_payload["status"] = effective_status
            if not include_body:
                base_payload["body_markdown"] = ""
            views.append(
                SpecView(
                    **base_payload,
                    dependents=sorted(dependents_map.get(spec.id, [])),
                    unmet_dependencies=unmet,
                    active_gate=active_gate,
                    gate_reason=gate_reason,
                    suggested_cli=suggested_cli,
                    latest_run_id=latest_run.id if latest_run else None,
                    latest_run_phase=latest_run.phase if latest_run else None,
                    autofix_round=autofix_round,
                    pr_number=pr_number,
                    pr_url=pr_url,
                    updated_at=effective_updated_at,
                    runs_count=runs_count,
                    latest_run_started_at=latest_run.started_at if latest_run else None,
                    branch_member_ids=branch_member_ids,
                    branch_merged_count=branch_merged_count,
                    branch_total_count=branch_total_count,
                    pending_branch_specs=pending_branch_specs,
                    promotion_spec_id=promotion_spec_id,
                    landed_on_default_branch=landed_on_default_branch,
                    handoff_stage=handoff_stage,
                    handoff_state=handoff_state,
                    executor_host=executor_host,
                    dispatch_error_excerpt=dispatch_error_excerpt,
                    handoff=projected_handoff,
                )
            )
        return views

    # ------------------------------------------------------------------
    # Event Ledger & Async SSE Pub/Sub Broker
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
        """Persist an event to SQLite and broadcast it to all live async SSE subscribers."""
        created_at = utc_now_iso()
        clean_payload = payload or {}
        with self._lock, self._conn:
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
                    json.dumps(clean_payload),
                    created_at,
                ),
            )
            event_id = int(cursor.lastrowid or 0)
            subscribers_snapshot = list(self._subscribers)

        event = RuntimeEvent(
            id=event_id,
            event_type=event_type,
            spec_id=spec_id,
            run_id=run_id,
            message=message,
            payload=clean_payload,
            created_at=created_at,
        )

        for loop, queue in subscribers_snapshot:
            if not loop.is_closed():
                loop.call_soon_threadsafe(queue.put_nowait, event)

        return event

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
        return [
            RuntimeEvent(
                id=int(row["id"]),
                event_type=row["event_type"],
                spec_id=row["spec_id"],
                run_id=row["run_id"],
                message=row["message"],
                payload=json.loads(row["payload_json"]),
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def latest_event_id(self) -> int:
        """Return the highest event ID currently persisted, or 0 if empty."""
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM events").fetchone()
        return int(row["max_id"]) if row else 0

    @asynccontextmanager
    async def subscribe(self) -> AsyncIterator[asyncio.Queue[RuntimeEvent]]:
        """Register an async queue receiving live `RuntimeEvent` broadcasts."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[RuntimeEvent] = asyncio.Queue()
        entry = (loop, queue)
        with self._lock:
            self._subscribers.add(entry)
        try:
            yield queue
        finally:
            with self._lock:
                self._subscribers.discard(entry)

    # ------------------------------------------------------------------
    # Local Pull Request Metadata Persistence (for `LocalGitAdapter`)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_pr(row: sqlite3.Row) -> PullRequestInfo:
        number = int(row["number"])
        return PullRequestInfo(
            number=number,
            url=f"local://pr/{number}",
            branch_name=row["branch_name"],
            target_branch=row["target_branch"],
            head_sha=row["head_sha"],
            state=PullRequestState(row["state"]),
            approved=bool(row["approved"]),
            checks_status=CheckStatus(row["checks_status"]),
            checks_summary=row["checks_summary"],
            mergeable=True,
        )

    def upsert_local_pr(
        self,
        *,
        spec_id: str,
        branch_name: str,
        target_branch: str,
        title: str,
        body: str,
        head_sha: str,
    ) -> PullRequestInfo:
        """Create or update an offline simulated Pull Request record."""
        now = utc_now_iso()
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT * FROM local_prs WHERE branch_name = ?",
                (branch_name,),
            ).fetchone()
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO local_prs (
                        spec_id, branch_name, target_branch, title, body,
                        head_sha, state, approved, checks_status, checks_summary,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'passed', 'Local checks clean', ?, ?)
                    """,
                    (
                        spec_id,
                        branch_name,
                        target_branch,
                        title,
                        body,
                        head_sha,
                        PullRequestState.OPEN.value,
                        now,
                        now,
                    ),
                )
            else:
                reopening_for_new_cycle = (
                    existing["state"] != PullRequestState.OPEN.value
                    or existing["spec_id"] != spec_id
                )
                if reopening_for_new_cycle:
                    self._conn.execute(
                        """
                        UPDATE local_prs SET
                            spec_id=?,
                            target_branch=?,
                            title=?,
                            body=?,
                            head_sha=?,
                            state=?,
                            approved=0,
                            approver=NULL,
                            merge_sha=NULL,
                            comments_json='[]',
                            updated_at=?
                        WHERE branch_name=?
                        """,
                        (
                            spec_id,
                            target_branch,
                            title,
                            body,
                            head_sha,
                            PullRequestState.OPEN.value,
                            now,
                            branch_name,
                        ),
                    )
                else:
                    # Reset approval if a new commit was pushed to the PR branch
                    keep_approved = (
                        int(existing["approved"]) if existing["head_sha"] == head_sha else 0
                    )
                    self._conn.execute(
                        """
                        UPDATE local_prs SET
                            target_branch=?,
                            title=?,
                            body=?,
                            head_sha=?,
                            state=?,
                            approved=?,
                            updated_at=?
                        WHERE branch_name=?
                        """,
                        (
                            target_branch,
                            title,
                            body,
                            head_sha,
                            PullRequestState.OPEN.value,
                            keep_approved,
                            now,
                            branch_name,
                        ),
                    )
            row = self._conn.execute(
                "SELECT * FROM local_prs WHERE branch_name = ?",
                (branch_name,),
            ).fetchone()
        assert row is not None
        return self._row_to_pr(row)

    def get_local_pr(
        self, *, branch_name: str | None = None, pr_number: int | None = None
    ) -> PullRequestInfo | None:
        """Fetch an offline Pull Request by `pr_number` or `branch_name`."""
        with self._lock:
            if pr_number is not None:
                row = self._conn.execute(
                    "SELECT * FROM local_prs WHERE number = ?", (pr_number,)
                ).fetchone()
            elif branch_name is not None:
                row = self._conn.execute(
                    "SELECT * FROM local_prs WHERE branch_name = ?", (branch_name,)
                ).fetchone()
            else:
                row = None
        return self._row_to_pr(row) if row else None

    def append_local_pr_comment(self, *, pr_number: int, body: str) -> None:
        """Record a review/verification comment on an offline Pull Request."""
        now = utc_now_iso()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT comments_json FROM local_prs WHERE number = ?", (pr_number,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Local PR #{pr_number} not found")
            comments: list[dict[str, str]] = json.loads(row["comments_json"])
            comments.append({"body": body, "created_at": now})
            self._conn.execute(
                "UPDATE local_prs SET comments_json=?, updated_at=? WHERE number=?",
                (json.dumps(comments), now, pr_number),
            )

    def list_local_pr_comments(self, *, pr_number: int) -> list[dict[str, str]]:
        """List comments recorded on an offline Pull Request."""
        with self._lock:
            row = self._conn.execute(
                "SELECT comments_json FROM local_prs WHERE number = ?", (pr_number,)
            ).fetchone()
        if row is None:
            return []
        result: list[dict[str, str]] = json.loads(row["comments_json"])
        return result

    def set_local_pr_approved(
        self, *, pr_number: int, approver: str = "engineer"
    ) -> PullRequestInfo:
        """Mark an offline Pull Request as approved by a human reviewer."""
        now = utc_now_iso()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE local_prs SET approved=1, approver=?, updated_at=? WHERE number=?",
                (approver, now, pr_number),
            )
            row = self._conn.execute(
                "SELECT * FROM local_prs WHERE number = ?", (pr_number,)
            ).fetchone()
        if row is None:
            raise KeyError(f"Local PR #{pr_number} not found")
        return self._row_to_pr(row)

    def set_local_pr_merged(self, *, pr_number: int, merge_sha: str) -> PullRequestInfo:
        """Mark an offline Pull Request as merged with `merge_sha`."""
        now = utc_now_iso()
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE local_prs
                SET state=?, merge_sha=?, updated_at=?
                WHERE number=?
                """,
                (PullRequestState.MERGED.value, merge_sha, now, pr_number),
            )
            row = self._conn.execute(
                "SELECT * FROM local_prs WHERE number = ?", (pr_number,)
            ).fetchone()
        if row is None:
            raise KeyError(f"Local PR #{pr_number} not found")
        return self._row_to_pr(row)

    def list_open_local_prs(self, branch_prefix: str = "fc/") -> list[PullRequestInfo]:
        """List open offline Pull Requests whose branch starts with `branch_prefix`."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM local_prs WHERE state = ? ORDER BY number ASC",
                (PullRequestState.OPEN.value,),
            ).fetchall()
        prs = [self._row_to_pr(row) for row in rows]
        if branch_prefix:
            prs = [pr for pr in prs if pr.branch_name.startswith(branch_prefix)]
        return prs

    def set_local_commit_status(
        self,
        sha: str,
        state: str,
        context: str,
        description: str = "",
        target_url: str | None = None,
    ) -> None:
        """Persist or update a local commit status keyed by `(sha, context)`."""
        clean_sha = sha.strip()
        clean_context = context.strip()
        clean_state = state.strip().lower()
        if not clean_sha:
            raise ValueError("Commit SHA cannot be empty")
        if not clean_context:
            raise ValueError("Commit status context cannot be empty")
        if not clean_state:
            raise ValueError("Commit status state cannot be empty")
        now = utc_now_iso()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO local_commit_statuses (
                    sha, context, state, description, target_url, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(sha, context) DO UPDATE SET
                    state=excluded.state,
                    description=excluded.description,
                    target_url=excluded.target_url,
                    updated_at=excluded.updated_at
                """,
                (clean_sha, clean_context, clean_state, description, target_url, now),
            )

    def list_local_commit_statuses(self, sha: str | None = None) -> list[dict[str, Any]]:
        """List recorded local commit statuses, optionally filtered by commit `sha`."""
        with self._lock:
            if sha is not None:
                rows = self._conn.execute(
                    "SELECT * FROM local_commit_statuses WHERE sha = ? ORDER BY context ASC",
                    (sha.strip(),),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM local_commit_statuses ORDER BY sha ASC, context ASC"
                ).fetchall()
        return [
            {
                "sha": str(row["sha"]),
                "context": str(row["context"]),
                "state": str(row["state"]),
                "description": str(row["description"]),
                "target_url": row["target_url"],
                "updated_at": str(row["updated_at"]),
            }
            for row in rows
        ]
