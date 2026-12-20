"""Versioned SQLite schema migrations for ForgeCruise M7."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

MIGRATION_V1 = """
CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plans (
    plan_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    etag TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_plans_project ON plans(project_id);

CREATE TABLE IF NOT EXISTS review_comments (
    comment_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL REFERENCES plans(plan_id) ON DELETE CASCADE,
    blocking INTEGER NOT NULL,
    resolved INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_comments_plan ON review_comments(plan_id);

CREATE TABLE IF NOT EXISTS revisions (
    revision_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL REFERENCES plans(plan_id) ON DELETE CASCADE,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    status TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(plan_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_revisions_plan ON revisions(plan_id);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    revision_id TEXT NOT NULL REFERENCES revisions(revision_id) ON DELETE CASCADE,
    plan_id TEXT NOT NULL REFERENCES plans(plan_id) ON DELETE CASCADE,
    approver TEXT NOT NULL,
    solo_mode INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    approved_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_approvals_revision ON approvals(revision_id);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    plan_id TEXT NOT NULL REFERENCES plans(plan_id) ON DELETE CASCADE,
    revision_id TEXT NOT NULL UNIQUE REFERENCES revisions(revision_id) ON DELETE CASCADE,
    state TEXT NOT NULL,
    lease_epoch INTEGER NOT NULL,
    version INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_project ON runs(project_id);
CREATE INDEX IF NOT EXISTS idx_runs_plan ON runs(plan_id);

CREATE TABLE IF NOT EXISTS task_graphs (
    run_id TEXT PRIMARY KEY REFERENCES runs(run_id) ON DELETE CASCADE,
    graph_id TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    attempt_seq INTEGER NOT NULL,
    lease_epoch INTEGER NOT NULL,
    state TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    UNIQUE(run_id, node_id, attempt_seq)
);
CREATE INDEX IF NOT EXISTS idx_attempts_run ON attempts(run_id);

CREATE TABLE IF NOT EXISTS budget_ledger (
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    attempt_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    repair_rounds_delta INTEGER NOT NULL DEFAULT 0,
    infra_retries_delta INTEGER NOT NULL DEFAULT 0,
    wall_ms_delta INTEGER NOT NULL DEFAULT 0,
    tokens_delta INTEGER NOT NULL DEFAULT 0,
    cost_amount_delta REAL NOT NULL DEFAULT 0.0,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY(attempt_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_budget_run ON budget_ledger(run_id);

CREATE TABLE IF NOT EXISTS candidates (
    candidate_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    valid INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_candidates_run ON candidates(run_id);

CREATE TABLE IF NOT EXISTS bundles (
    bundle_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL REFERENCES candidates(candidate_id) ON DELETE CASCADE,
    bundle_digest TEXT NOT NULL,
    valid INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bundles_run ON bundles(run_id);

CREATE TABLE IF NOT EXISTS decisions (
    decision_id TEXT PRIMARY KEY,
    bundle_id TEXT NOT NULL REFERENCES bundles(bundle_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    action TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    decided_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_decisions_bundle ON decisions(bundle_id);

CREATE TABLE IF NOT EXISTS merge_intents (
    intent_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    bundle_id TEXT NOT NULL REFERENCES bundles(bundle_id) ON DELETE CASCADE,
    state TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_merge_intents_run ON merge_intents(run_id);

CREATE TABLE IF NOT EXISTS exceptions (
    exception_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL,
    root_cause TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    state TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_exceptions_active
    ON exceptions(project_id, root_cause, scope_key)
    WHERE state = 'Open';
CREATE INDEX IF NOT EXISTS idx_exceptions_project ON exceptions(project_id);

CREATE TABLE IF NOT EXISTS outbox_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    event_type TEXT NOT NULL,
    project_id TEXT NOT NULL,
    aggregate_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outbox_project ON outbox_events(project_id, seq);
CREATE INDEX IF NOT EXISTS idx_outbox_aggregate ON outbox_events(aggregate_id, seq);

CREATE TABLE IF NOT EXISTS idempotency_records (
    project_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    operation TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(project_id, actor, operation, idempotency_key)
);

CREATE TABLE IF NOT EXISTS experiments (
    experiment_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    state TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

MIGRATIONS: list[tuple[int, str]] = [
    (1, MIGRATION_V1),
    (
        2,
        """
CREATE UNIQUE INDEX one_decision ON decisions(bundle_id);
CREATE UNIQUE INDEX one_merge ON merge_intents(bundle_id);
CREATE TABLE path_grants(revision_id TEXT PRIMARY KEY REFERENCES revisions(revision_id),
 digest TEXT NOT NULL, actor TEXT NOT NULL);
CREATE TABLE publications(run_id TEXT PRIMARY KEY REFERENCES runs(run_id),
 candidate_id TEXT UNIQUE NOT NULL REFERENCES candidates(candidate_id), staged TEXT NOT NULL);
CREATE TABLE reservations(attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
 run_id TEXT NOT NULL REFERENCES runs(run_id), tokens INTEGER NOT NULL, wall_ms INTEGER NOT NULL);
CREATE TABLE pins(run_id TEXT PRIMARY KEY REFERENCES runs(run_id));
CREATE TABLE gc_objects(digest TEXT PRIMARY KEY, orphaned_at TEXT NOT NULL, deleted_at TEXT);
CREATE TABLE members(actor_id TEXT PRIMARY KEY, git_identity TEXT UNIQUE NOT NULL,
 role TEXT NOT NULL, verifier TEXT UNIQUE NOT NULL, issued TEXT NOT NULL);
""",
    ),
    (
        3,
        """
CREATE TABLE phase_reservations(attempt_id TEXT PRIMARY KEY,
 run_id TEXT NOT NULL UNIQUE REFERENCES runs(run_id),
 tokens INTEGER NOT NULL, wall_ms INTEGER NOT NULL);
CREATE VIEW outstanding_usage AS SELECT * FROM reservations
 UNION ALL SELECT * FROM phase_reservations;
""",
    ),
]


def apply_migrations(conn: sqlite3.Connection) -> int:
    """Apply all pending SQLite schema migrations idempotently and return current version."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    )
    row = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
    current = int(row[0]) if row else 0
    if current > MIGRATIONS[-1][0]:
        raise RuntimeError("Database requires a newer ForgeCruise")
    for version, sql in MIGRATIONS:
        if version <= current:
            continue
        conn.executescript("BEGIN IMMEDIATE;\n" + sql)
        conn.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
            (version, datetime.now(UTC).isoformat()),
        )
        conn.commit()
        current = version
    return current
