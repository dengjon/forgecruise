"""Runs, timeline steps, review findings, evidence persistence, and atomic claiming."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from forgecruise.models import (
    EvidenceBrief,
    FileDiffStat,
    FindingDisposition,
    FindingSeverity,
    NeedsHumanGate,
    ReviewFinding,
    RunDetail,
    RunPhase,
    RunRecord,
    RunStage,
    StepKind,
    StepStatus,
    StructuralDiff,
    TimelineStep,
    utc_now_iso,
)
from forgecruise.store.schema import _StoreBase


class _RunsMixin(_StoreBase):
    """Persistence operations for Runs, TimelineSteps, ReviewFindings, and EvidenceBriefs."""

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
        structural_diff: StructuralDiff | None = None,
    ) -> None:
        """Persist deterministic `diff_stats`, `evidence_brief`, and/or `structural_diff`."""
        updates: list[str] = []
        params: list[Any] = []
        if diff_stats is not None:
            updates.append("diff_stats_json=?")
            params.append(json.dumps([item.model_dump(mode="json") for item in diff_stats]))
        if evidence_brief is not None:
            updates.append("evidence_brief_json=?")
            params.append(evidence_brief.model_dump_json())
        if structural_diff is not None:
            updates.append("structural_diff_json=?")
            params.append(structural_diff.model_dump_json())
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

    def list_run_structural_diffs(
        self,
        run_ids: set[str] | None = None,
    ) -> dict[str, StructuralDiff]:
        """Return persisted `StructuralDiff` payloads keyed by `run_id` for Harness diagnostics."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, structural_diff_json FROM runs "
                "WHERE structural_diff_json IS NOT NULL AND structural_diff_json != ''"
            ).fetchall()
        result: dict[str, StructuralDiff] = {}
        for row in rows:
            rid = str(row["id"])
            if run_ids is not None and rid not in run_ids:
                continue
            raw = row["structural_diff_json"]
            if not raw:
                continue
            try:
                result[rid] = StructuralDiff.model_validate_json(raw)
            except ValueError:
                continue
        return result

    def get_run_detail(self, run_id: str) -> RunDetail | None:
        """Load a `RunDetail` including steps, findings, diff stats, brief, and structural diff."""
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

        raw_sdiff = row["structural_diff_json"]
        structural_diff: StructuralDiff | None = None
        if raw_sdiff:
            try:
                structural_diff = StructuralDiff.model_validate_json(raw_sdiff)
            except ValueError:
                structural_diff = None

        return RunDetail(
            **run.model_dump(),
            steps=steps,
            findings=findings,
            diff_stats=diff_stats,
            evidence_brief=evidence_brief,
            structural_diff=structural_diff,
        )
