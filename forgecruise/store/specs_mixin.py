"""Specs index synchronization and enriched `SpecView` board projection queries."""

from __future__ import annotations

import json
import sqlite3

from forgecruise.models import (
    BaseSyncStrategy,
    DispatchMode,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    MergeStrategy,
    NeedsHumanGate,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecKind,
    SpecStatus,
    SpecView,
    utc_now_iso,
)
from forgecruise.store.runs_mixin import _RunsMixin
from forgecruise.store.schema import _ACTIVE_HANDOFF_STATES, _parse_iso_utc, _pick_newer_iso


class _SpecsMixin(_RunsMixin):
    """Spec indexing and enriched read-only `SpecView` projection helpers."""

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
