"""SQLite (WAL) single-writer repository with lease-epoch guards & outbox."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from forgecruise.canonical import sha256_canonical
from forgecruise.errors import LeaseStaleError, OptimisticLockError
from forgecruise.models import (
    AcceptanceDecision,
    Approval,
    Attempt,
    Candidate,
    EvidenceBundle,
    ExceptionRecord,
    ExceptionRootCause,
    ExperimentRecord,
    HarnessEvent,
    MergeIntent,
    Plan,
    PlanDraft,
    PlanRevision,
    Project,
    ReviewComment,
    Run,
    TaskGraph,
)
from forgecruise.storage.migrations import apply_migrations


def compute_draft_diff(current: PlanDraft, incoming: PlanDraft) -> dict[str, Any]:
    """Compute structured field and clause diff between two plan drafts for 412 responses."""
    cur = current.model_dump(mode="json")
    inc = incoming.model_dump(mode="json")
    changed_fields: dict[str, dict[str, Any]] = {}
    for key in sorted(set(cur.keys()) | set(inc.keys())):
        if key == "clauses":
            continue
        if cur.get(key) != inc.get(key):
            changed_fields[key] = {"current": cur.get(key), "incoming": inc.get(key)}

    cur_clauses = {c["clause_id"]: c for c in cur.get("clauses", [])}
    inc_clauses = {c["clause_id"]: c for c in inc.get("clauses", [])}
    clause_diff: dict[str, Any] = {}
    for cid in sorted(set(cur_clauses.keys()) | set(inc_clauses.keys())):
        if cid not in cur_clauses:
            clause_diff[cid] = {"status": "added_in_incoming", "incoming": inc_clauses[cid]}
        elif cid not in inc_clauses:
            clause_diff[cid] = {"status": "removed_in_incoming", "current": cur_clauses[cid]}
        elif cur_clauses[cid] != inc_clauses[cid]:
            clause_diff[cid] = {
                "status": "modified",
                "current": cur_clauses[cid],
                "incoming": inc_clauses[cid],
            }

    return {"fields": changed_fields, "clauses": clause_diff}


def compute_plan_etag(plan_id: str, version: int, draft: PlanDraft) -> str:
    return f"v{version}-{sha256_canonical(draft)[7:19]}"


class SQLiteRepository:
    """Single-writer SQLite (WAL) persistence implementation of StateRepository."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._tx_depth = 0
        self._conn = sqlite3.connect(
            self.db_path,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_pragmas()
        self._schema_version = apply_migrations(self._conn)

    def _configure_pragmas(self) -> None:
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        if self.db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = FULL")

    def journal_mode(self) -> str:
        row = self._conn.execute("PRAGMA journal_mode").fetchone()
        return str(row[0]).lower() if row else ""

    def foreign_keys_enabled(self) -> bool:
        row = self._conn.execute("PRAGMA foreign_keys").fetchone()
        return bool(row and int(row[0]) == 1)

    def schema_version(self) -> int:
        return self._schema_version

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Single-writer serialized transaction boundary (supports reentrant nesting)."""
        with self._lock:
            outermost = self._tx_depth == 0
            if outermost:
                self._conn.execute("BEGIN IMMEDIATE")
            self._tx_depth += 1
            try:
                yield
            except BaseException:
                self._tx_depth -= 1
                if outermost and self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            else:
                self._tx_depth -= 1
                if outermost and self._conn.in_transaction:
                    self._conn.execute("COMMIT")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- Projects --

    def save_project(self, project: Project) -> None:
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO projects(project_id, payload_json, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET payload_json = excluded.payload_json
                """,
                (
                    project.project_id,
                    project.model_dump_json(),
                    project.created_at.isoformat(),
                ),
            )

    def get_project(self, project_id: str) -> Project | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            return Project.model_validate_json(row["payload_json"]) if row else None

    def list_projects(self) -> list[Project]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload_json FROM projects ORDER BY created_at ASC"
            ).fetchall()
            return [Project.model_validate_json(r["payload_json"]) for r in rows]

    # -- Plans & Drafts (Optimistic Lock) --

    def save_plan(self, plan: Plan, *, expected_etag: str | None = None) -> Plan:
        with self.transaction():
            existing = self.get_plan(plan.plan_id)
            if existing is None:
                if expected_etag is not None and expected_etag != "":
                    raise OptimisticLockError(
                        f"Plan {plan.plan_id!r} does not exist for etag {expected_etag!r}",
                        details={"expected_etag": expected_etag, "current_etag": None},
                    )
                new_version = 1
                new_etag = compute_plan_etag(plan.plan_id, new_version, plan.draft)
                stored = plan.model_copy(update={"version": new_version, "etag": new_etag})
                self._conn.execute(
                    """
                    INSERT INTO plans(plan_id, project_id, version, etag, payload_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        stored.plan_id,
                        stored.project_id,
                        stored.version,
                        stored.etag,
                        stored.model_dump_json(),
                        stored.updated_at.isoformat(),
                    ),
                )
                return stored

            if expected_etag is not None and existing.etag != expected_etag:
                diff = compute_draft_diff(existing.draft, plan.draft)
                raise OptimisticLockError(
                    f"Optimistic lock conflict on plan {plan.plan_id!r}: "
                    f"expected etag {expected_etag!r}, current etag {existing.etag!r}",
                    details={
                        "plan_id": plan.plan_id,
                        "expected_etag": expected_etag,
                        "current_etag": existing.etag,
                        "current_version": existing.version,
                        "diff": diff,
                    },
                )

            new_version = existing.version + 1
            new_etag = compute_plan_etag(plan.plan_id, new_version, plan.draft)
            stored = plan.model_copy(update={"version": new_version, "etag": new_etag})
            cur = self._conn.execute(
                """
                UPDATE plans
                SET version = ?, etag = ?, payload_json = ?, updated_at = ?
                WHERE plan_id = ? AND etag = ?
                """,
                (
                    stored.version,
                    stored.etag,
                    stored.model_dump_json(),
                    stored.updated_at.isoformat(),
                    stored.plan_id,
                    existing.etag,
                ),
            )
            if cur.rowcount != 1:
                raise OptimisticLockError(
                    f"Concurrent write conflict on plan {plan.plan_id!r}",
                    details={"plan_id": plan.plan_id},
                )
            return stored

    def get_plan(self, plan_id: str) -> Plan | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM plans WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
            return Plan.model_validate_json(row["payload_json"]) if row else None

    def list_plans(self, project_id: str | None = None) -> list[Plan]:
        with self._lock:
            if project_id is not None:
                rows = self._conn.execute(
                    "SELECT payload_json FROM plans WHERE project_id = ? ORDER BY updated_at ASC",
                    (project_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT payload_json FROM plans ORDER BY updated_at ASC"
                ).fetchall()
            return [Plan.model_validate_json(r["payload_json"]) for r in rows]

    # -- Review Comments --

    def save_comment(self, comment: ReviewComment) -> None:
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO review_comments(
                    comment_id, plan_id, blocking, resolved, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(comment_id) DO UPDATE SET
                    blocking = excluded.blocking,
                    resolved = excluded.resolved,
                    payload_json = excluded.payload_json
                """,
                (
                    comment.comment_id,
                    comment.plan_id,
                    int(comment.blocking),
                    int(comment.resolved),
                    comment.model_dump_json(),
                    comment.created_at.isoformat(),
                ),
            )

    def get_comment(self, comment_id: str) -> ReviewComment | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM review_comments WHERE comment_id = ?",
                (comment_id,),
            ).fetchone()
            return ReviewComment.model_validate_json(row["payload_json"]) if row else None

    def list_comments(self, plan_id: str) -> list[ReviewComment]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload_json FROM review_comments "
                "WHERE plan_id = ? ORDER BY created_at ASC",
                (plan_id,),
            ).fetchall()
            return [ReviewComment.model_validate_json(r["payload_json"]) for r in rows]

    # -- Revisions & Approvals --

    def save_revision(self, revision: PlanRevision) -> None:
        with self.transaction():
            existing = self.get_revision(revision.revision_id)
            if existing and (
                revision.content_digest != existing.content_digest
                or revision.compute_content_digest() != existing.compute_content_digest()
            ):
                raise OptimisticLockError("Frozen revision changed")
            self._conn.execute(
                """
                INSERT INTO revisions(
                    revision_id, plan_id, project_id, seq, status,
                    content_digest, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(revision_id) DO UPDATE SET
                    status = excluded.status,
                    payload_json = excluded.payload_json
                """,
                (
                    revision.revision_id,
                    revision.plan_id,
                    revision.project_id,
                    revision.seq,
                    revision.status.value,
                    revision.content_digest,
                    revision.model_dump_json(),
                    revision.created_at.isoformat(),
                ),
            )

    def get_revision(self, revision_id: str) -> PlanRevision | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM revisions WHERE revision_id = ?",
                (revision_id,),
            ).fetchone()
            return PlanRevision.model_validate_json(row["payload_json"]) if row else None

    def list_revisions(self, plan_id: str) -> list[PlanRevision]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload_json FROM revisions WHERE plan_id = ? ORDER BY seq ASC",
                (plan_id,),
            ).fetchall()
            return [PlanRevision.model_validate_json(r["payload_json"]) for r in rows]

    def save_approval(self, approval: Approval) -> None:
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO approvals(
                    approval_id, revision_id, plan_id, approver, solo_mode,
                    payload_json, approved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(approval_id) DO NOTHING
                """,
                (
                    approval.approval_id,
                    approval.revision_id,
                    approval.plan_id,
                    approval.approver,
                    int(approval.solo_mode),
                    approval.model_dump_json(),
                    approval.approved_at.isoformat(),
                ),
            )

    def list_approvals(self, revision_id: str) -> list[Approval]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload_json FROM approvals WHERE revision_id = ? ORDER BY approved_at ASC",
                (revision_id,),
            ).fetchall()
            return [Approval.model_validate_json(r["payload_json"]) for r in rows]

    # -- Runs, TaskGraphs & Attempts (Lease-Epoch Guarded) --

    def save_run(self, run: Run, *, expected_lease_epoch: int | None = None) -> None:
        with self.transaction():
            existing = self.get_run(run.run_id)
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO runs(
                        run_id, project_id, plan_id, revision_id, state,
                        lease_epoch, version, payload_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run.run_id,
                        run.project_id,
                        run.plan_id,
                        run.revision_id,
                        run.state.value,
                        run.lease_epoch,
                        run.version,
                        run.model_dump_json(),
                        run.updated_at.isoformat(),
                    ),
                )
                return

            if expected_lease_epoch is not None:
                cur = self._conn.execute(
                    """
                    UPDATE runs
                    SET state = ?, lease_epoch = ?, version = ?, payload_json = ?, updated_at = ?
                    WHERE run_id = ? AND lease_epoch = ?
                    """,
                    (
                        run.state.value,
                        run.lease_epoch,
                        run.version,
                        run.model_dump_json(),
                        run.updated_at.isoformat(),
                        run.run_id,
                        expected_lease_epoch,
                    ),
                )
                if cur.rowcount != 1:
                    raise LeaseStaleError(
                        f"Stale lease_epoch={expected_lease_epoch} on run {run.run_id!r} "
                        f"(current={existing.lease_epoch})",
                        details={
                            "run_id": run.run_id,
                            "expected_lease_epoch": expected_lease_epoch,
                            "current_lease_epoch": existing.lease_epoch,
                        },
                    )
            else:
                self._conn.execute(
                    """
                    UPDATE runs
                    SET state = ?, lease_epoch = ?, version = ?, payload_json = ?, updated_at = ?
                    WHERE run_id = ?
                    """,
                    (
                        run.state.value,
                        run.lease_epoch,
                        run.version,
                        run.model_dump_json(),
                        run.updated_at.isoformat(),
                        run.run_id,
                    ),
                )

    def get_run(self, run_id: str) -> Run | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            return Run.model_validate_json(row["payload_json"]) if row else None

    def get_run_by_revision(self, revision_id: str) -> Run | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM runs WHERE revision_id = ?",
                (revision_id,),
            ).fetchone()
            return Run.model_validate_json(row["payload_json"]) if row else None

    def list_runs(self, project_id: str | None = None) -> list[Run]:
        with self._lock:
            if project_id is not None:
                rows = self._conn.execute(
                    "SELECT payload_json FROM runs WHERE project_id = ? ORDER BY updated_at ASC",
                    (project_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT payload_json FROM runs ORDER BY updated_at ASC"
                ).fetchall()
            return [Run.model_validate_json(r["payload_json"]) for r in rows]

    def save_task_graph(self, graph: TaskGraph) -> None:
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO task_graphs(run_id, graph_id, payload_json)
                VALUES (?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    graph_id = excluded.graph_id,
                    payload_json = excluded.payload_json
                """,
                (graph.run_id, graph.graph_id, graph.model_dump_json()),
            )

    def get_task_graph(self, run_id: str) -> TaskGraph | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM task_graphs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            return TaskGraph.model_validate_json(row["payload_json"]) if row else None

    def save_attempt(
        self,
        attempt: Attempt,
        *,
        expected_lease_epoch: int | None = None,
    ) -> None:
        with self.transaction():
            existing = self.get_attempt(attempt.attempt_id)
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO attempts(
                        attempt_id, run_id, node_id, attempt_seq,
                        lease_epoch, state, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        attempt.attempt_id,
                        attempt.run_id,
                        attempt.node_id,
                        attempt.attempt_seq,
                        attempt.lease_epoch,
                        attempt.state.value,
                        attempt.model_dump_json(),
                    ),
                )
                return

            if expected_lease_epoch is not None:
                cur = self._conn.execute(
                    """
                    UPDATE attempts
                    SET state = ?, payload_json = ?
                    WHERE attempt_id = ? AND lease_epoch = ?
                    """,
                    (
                        attempt.state.value,
                        attempt.model_dump_json(),
                        attempt.attempt_id,
                        expected_lease_epoch,
                    ),
                )
                if cur.rowcount != 1:
                    raise LeaseStaleError(
                        f"Stale lease_epoch={expected_lease_epoch} on attempt "
                        f"{attempt.attempt_id!r} (current={existing.lease_epoch})",
                        details={
                            "attempt_id": attempt.attempt_id,
                            "expected_lease_epoch": expected_lease_epoch,
                            "current_lease_epoch": existing.lease_epoch,
                        },
                    )
            else:
                self._conn.execute(
                    """
                    UPDATE attempts SET state = ?, payload_json = ? WHERE attempt_id = ?
                    """,
                    (attempt.state.value, attempt.model_dump_json(), attempt.attempt_id),
                )

    def get_attempt(self, attempt_id: str) -> Attempt | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            return Attempt.model_validate_json(row["payload_json"]) if row else None

    def list_attempts(self, run_id: str) -> list[Attempt]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload_json FROM attempts WHERE run_id = ? ORDER BY attempt_seq ASC",
                (run_id,),
            ).fetchall()
            return [Attempt.model_validate_json(r["payload_json"]) for r in rows]

    # -- Budget Ledger (Idempotent by attempt_id + seq) --

    def record_budget_entry(
        self,
        *,
        run_id: str,
        attempt_id: str,
        seq: int,
        repair_rounds_delta: int = 0,
        infra_retries_delta: int = 0,
        wall_ms_delta: int = 0,
        tokens_delta: int = 0,
        cost_amount_delta: float = 0.0,
        recorded_at: datetime,
    ) -> bool:
        with self.transaction():
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO budget_ledger(
                    run_id, attempt_id, seq,
                    repair_rounds_delta, infra_retries_delta,
                    wall_ms_delta, tokens_delta, cost_amount_delta, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    attempt_id,
                    seq,
                    repair_rounds_delta,
                    infra_retries_delta,
                    wall_ms_delta,
                    tokens_delta,
                    cost_amount_delta,
                    recorded_at.isoformat(),
                ),
            )
            return cur.rowcount == 1

    # -- Candidates, Bundles, Decisions, MergeIntents --

    def save_candidate(self, candidate: Candidate) -> None:
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO candidates(candidate_id, run_id, valid, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(candidate_id) DO UPDATE SET
                    valid = excluded.valid,
                    payload_json = excluded.payload_json
                """,
                (
                    candidate.candidate_id,
                    candidate.run_id,
                    int(candidate.valid),
                    candidate.model_dump_json(),
                    candidate.created_at.isoformat(),
                ),
            )

    def get_candidate(self, candidate_id: str) -> Candidate | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM candidates WHERE candidate_id = ?",
                (candidate_id,),
            ).fetchone()
            return Candidate.model_validate_json(row["payload_json"]) if row else None

    def list_candidates(self, run_id: str) -> list[Candidate]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload_json FROM candidates WHERE run_id = ? ORDER BY created_at ASC",
                (run_id,),
            ).fetchall()
            return [Candidate.model_validate_json(r["payload_json"]) for r in rows]

    def save_bundle(self, bundle: EvidenceBundle) -> None:
        with self.transaction():
            existing = self.get_bundle(bundle.bundle_id)
            if existing and (
                existing.compute_digest() != bundle.compute_digest()
                or existing.seal != bundle.seal
                or (not existing.valid and bundle.valid)
            ):
                raise OptimisticLockError("Sealed evidence cannot change")
            self._conn.execute(
                """
                INSERT INTO bundles(
                    bundle_id, run_id, candidate_id, bundle_digest,
                    valid, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bundle_id) DO UPDATE SET
                    valid = excluded.valid,
                    payload_json = excluded.payload_json
                """,
                (
                    bundle.bundle_id,
                    bundle.run_id,
                    bundle.candidate_id,
                    bundle.bundle_digest,
                    int(bundle.valid),
                    bundle.model_dump_json(),
                    bundle.created_at.isoformat(),
                ),
            )

    def get_bundle(self, bundle_id: str) -> EvidenceBundle | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM bundles WHERE bundle_id = ?",
                (bundle_id,),
            ).fetchone()
            return EvidenceBundle.model_validate_json(row["payload_json"]) if row else None

    def list_bundles(self, run_id: str | None = None) -> list[EvidenceBundle]:
        with self._lock:
            if run_id is not None:
                rows = self._conn.execute(
                    "SELECT payload_json FROM bundles WHERE run_id = ? ORDER BY created_at ASC",
                    (run_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT payload_json FROM bundles ORDER BY created_at ASC"
                ).fetchall()
            return [EvidenceBundle.model_validate_json(r["payload_json"]) for r in rows]

    def save_decision(self, decision: AcceptanceDecision) -> None:
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO decisions(
                    decision_id, bundle_id, run_id, action, payload_json, decided_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    decision.decision_id,
                    decision.bundle_id,
                    decision.run_id,
                    decision.action.value,
                    decision.model_dump_json(),
                    decision.decided_at.isoformat(),
                ),
            )

    def list_decisions(self, bundle_id: str) -> list[AcceptanceDecision]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload_json FROM decisions WHERE bundle_id = ? ORDER BY decided_at ASC",
                (bundle_id,),
            ).fetchall()
            return [AcceptanceDecision.model_validate_json(r["payload_json"]) for r in rows]

    def save_merge_intent(self, intent: MergeIntent) -> None:
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO merge_intents(
                    intent_id, idempotency_key, run_id, bundle_id,
                    state, payload_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(intent_id) DO UPDATE SET
                    state = excluded.state,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (
                    intent.intent_id,
                    intent.idempotency_key,
                    intent.run_id,
                    intent.bundle_id,
                    intent.state.value,
                    intent.model_dump_json(),
                    intent.updated_at.isoformat(),
                ),
            )

    def get_merge_intent(self, intent_id: str) -> MergeIntent | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM merge_intents WHERE intent_id = ?",
                (intent_id,),
            ).fetchone()
            return MergeIntent.model_validate_json(row["payload_json"]) if row else None

    def get_merge_intent_by_key(self, idempotency_key: str) -> MergeIntent | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM merge_intents WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            return MergeIntent.model_validate_json(row["payload_json"]) if row else None

    def list_merge_intents(self, run_id: str) -> list[MergeIntent]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload_json FROM merge_intents WHERE run_id = ? ORDER BY rowid ASC",
                (run_id,),
            ).fetchall()
            return [MergeIntent.model_validate_json(r["payload_json"]) for r in rows]

    # -- Exceptions (Deduplicated Open per project + root_cause + scope_key) --

    def find_open_exception(
        self,
        project_id: str,
        root_cause: ExceptionRootCause,
        scope_key: str,
    ) -> ExceptionRecord | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT payload_json FROM exceptions
                WHERE project_id = ? AND root_cause = ? AND scope_key = ? AND state = 'Open'
                """,
                (project_id, root_cause.value, scope_key),
            ).fetchone()
            return ExceptionRecord.model_validate_json(row["payload_json"]) if row else None

    def upsert_open_exception(self, exc: ExceptionRecord) -> ExceptionRecord:
        with self.transaction():
            existing = self.find_open_exception(exc.project_id, exc.root_cause, exc.scope_key)
            if existing is not None:
                merged_runs = sorted(set(existing.affected_run_ids) | set(exc.affected_run_ids))
                merged_details = {**existing.details, **exc.details}
                updated = existing.model_copy(
                    update={
                        "summary": exc.summary,
                        "details": merged_details,
                        "affected_run_ids": merged_runs,
                    }
                )
                self.save_exception(updated)
                return updated
            self.save_exception(exc)
            return exc

    def save_exception(self, exc: ExceptionRecord) -> None:
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO exceptions(
                    exception_id, project_id, run_id, root_cause,
                    scope_key, state, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(exception_id) DO UPDATE SET
                    state = excluded.state,
                    payload_json = excluded.payload_json
                """,
                (
                    exc.exception_id,
                    exc.project_id,
                    exc.run_id,
                    exc.root_cause.value,
                    exc.scope_key,
                    exc.state.value,
                    exc.model_dump_json(),
                    exc.created_at.isoformat(),
                ),
            )

    def get_exception(self, exception_id: str) -> ExceptionRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM exceptions WHERE exception_id = ?",
                (exception_id,),
            ).fetchone()
            return ExceptionRecord.model_validate_json(row["payload_json"]) if row else None

    def list_exceptions(
        self,
        project_id: str | None = None,
        run_id: str | None = None,
    ) -> list[ExceptionRecord]:
        with self._lock:
            clauses: list[str] = []
            params: list[Any] = []
            if project_id is not None:
                clauses.append("project_id = ?")
                params.append(project_id)
            if run_id is not None:
                clauses.append(
                    "(run_id = ? OR EXISTS (SELECT 1 FROM "
                    "json_each(payload_json,'$.affected_run_ids') WHERE value=?))"
                )
                params.extend([run_id, run_id])
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = self._conn.execute(
                f"SELECT payload_json FROM exceptions {where} ORDER BY created_at ASC",
                params,
            ).fetchall()
            return [ExceptionRecord.model_validate_json(r["payload_json"]) for r in rows]

    # -- Outbox Events --

    def append_event(self, event: HarnessEvent) -> HarnessEvent:
        with self.transaction():
            existing = self._conn.execute(
                "SELECT seq, payload_json FROM outbox_events WHERE event_id = ?",
                (event.id,),
            ).fetchone()
            if existing is not None:
                return HarnessEvent.model_validate_json(existing["payload_json"])

            cur = self._conn.execute(
                """
                INSERT INTO outbox_events(
                    event_id, event_type, project_id, aggregate_id, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    event.id,
                    event.type,
                    event.project,
                    event.aggregate,
                    "{}",
                    event.at.isoformat(),
                ),
            )
            seq = int(cur.lastrowid or 0)
            assigned = event.model_copy(update={"seq": seq})
            self._conn.execute(
                "UPDATE outbox_events SET payload_json = ? WHERE seq = ?",
                (assigned.model_dump_json(by_alias=True), seq),
            )
            return assigned

    def list_events(
        self,
        *,
        after_seq: int = 0,
        project_id: str | None = None,
        aggregate_id: str | None = None,
        limit: int = 1000,
    ) -> list[HarnessEvent]:
        with self._lock:
            clauses = ["seq > ?"]
            params: list[Any] = [after_seq]
            if project_id is not None:
                clauses.append("project_id = ?")
                params.append(project_id)
            if aggregate_id is not None:
                clauses.append("aggregate_id = ?")
                params.append(aggregate_id)
            params.append(limit)
            sql = (
                f"SELECT payload_json FROM outbox_events "
                f"WHERE {' AND '.join(clauses)} ORDER BY seq ASC LIMIT ?"
            )
            rows = self._conn.execute(sql, params).fetchall()
            return [HarnessEvent.model_validate_json(r["payload_json"]) for r in rows]

    def latest_event_seq(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(MAX(seq), 0) FROM outbox_events").fetchone()
            return int(row[0]) if row else 0

    # -- Idempotency Records --

    def get_idempotency_record(
        self,
        project_id: str,
        actor: str,
        operation: str,
        idempotency_key: str,
    ) -> tuple[str, int, dict[str, Any]] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT request_digest, status_code, response_json
                FROM idempotency_records
                WHERE project_id = ? AND actor = ? AND operation = ? AND idempotency_key = ?
                """,
                (project_id, actor, operation, idempotency_key),
            ).fetchone()
            if row is None:
                return None
            return (
                str(row["request_digest"]),
                int(row["status_code"]),
                json.loads(row["response_json"]),
            )

    def save_idempotency_record(
        self,
        project_id: str,
        actor: str,
        operation: str,
        idempotency_key: str,
        request_digest: str,
        status_code: int,
        response_body: dict[str, Any],
        created_at: datetime,
    ) -> None:
        with self.transaction():
            self._conn.execute(
                """
                INSERT OR IGNORE INTO idempotency_records(
                    project_id, actor, operation, idempotency_key,
                    request_digest, status_code, response_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    actor,
                    operation,
                    idempotency_key,
                    request_digest,
                    status_code,
                    json.dumps(response_body, sort_keys=True, ensure_ascii=False),
                    created_at.isoformat(),
                ),
            )

    # -- Experiments --

    def save_experiment(self, experiment: ExperimentRecord) -> None:
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO experiments(
                    experiment_id, project_id, state, payload_json, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(experiment_id) DO UPDATE SET
                    state = excluded.state,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (
                    experiment.experiment_id,
                    experiment.project_id,
                    experiment.state.value,
                    experiment.model_dump_json(),
                    experiment.updated_at.isoformat(),
                ),
            )

    def get_experiment(self, experiment_id: str) -> ExperimentRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM experiments WHERE experiment_id = ?",
                (experiment_id,),
            ).fetchone()
            return ExperimentRecord.model_validate_json(row["payload_json"]) if row else None

    def list_experiments(self, project_id: str | None = None) -> list[ExperimentRecord]:
        with self._lock:
            if project_id is not None:
                rows = self._conn.execute(
                    "SELECT payload_json FROM experiments WHERE project_id = ? "
                    "ORDER BY updated_at ASC",
                    (project_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT payload_json FROM experiments ORDER BY updated_at ASC"
                ).fetchall()
            return [ExperimentRecord.model_validate_json(r["payload_json"]) for r in rows]

    def execute(self, sql: str, params: tuple = ()) -> list:
        """Materialize query results while holding the connection lock."""
        with self._lock:
            return self._conn.execute(sql, params).fetchall()
