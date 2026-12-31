"""Read-only SpecView projection joining Specs, SQLite runs, and remote `fc/state` envelopes."""

from __future__ import annotations

import contextlib
import re
import shlex
import sqlite3
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from forgecruise.models import (
    BoundaryNonWaivableReason,
    BoundaryPauseSummary,
    ClusterEvidence,
    CodeAnchor,
    FailureCluster,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    HarnessSnapshot,
    LedgerResolutionVerdict,
    Lesson,
    LessonHealthSummary,
    NeedsHumanGate,
    PathBoundaryCheck,
    PendingBackport,
    ReviewFinding,
    RunDetail,
    RunPhase,
    RunRecord,
    RunStage,
    RuntimeEvent,
    SpecContract,
    SpecControls,
    SpecKind,
    SpecStatus,
    SpecView,
    StepStatus,
    TimelineStep,
    compute_boundary_pause_digest,
)
from forgecruise.research.models import (
    DiscoveryTask,
    FeasibilityTask,
    OptimizationTask,
    ResearchContract,
)

if TYPE_CHECKING:
    from forgecruise.config import ProjectConfig, WorkspaceContext
    from forgecruise.store import RuntimeStore

_ACTIVE_HANDOFF_STATES: frozenset[HandoffState] = frozenset(
    {
        HandoffState.CLAIMING,
        HandoffState.RUNNING,
        HandoffState.CONVERGING,
        HandoffState.READY_FOR_CONVERGE,
    }
)


def parse_iso_utc(raw: str | None) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp string into an aware UTC `datetime`, or return None."""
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


def pick_newer_iso(first: str | None, second: str | None) -> str | None:
    """Return the chronologically newer ISO-8601 timestamp string."""
    if not first:
        return second
    if not second:
        return first
    first_dt = parse_iso_utc(first)
    second_dt = parse_iso_utc(second)
    if first_dt is not None and second_dt is not None:
        return second if second_dt > first_dt else first
    return second if second > first else first


def _sanitize_cli_project_flag(cli_project_flag: str) -> str:
    """Return a shell-safe `--project <quoted>` flag string using `shlex.quote()`."""
    stripped = cli_project_flag.strip()
    if not stripped:
        return ""
    if stripped.startswith("--project="):
        proj_val = stripped[len("--project=") :].strip()
        return f" --project {shlex.quote(proj_val)}" if proj_val else ""
    if stripped.startswith("--project"):
        rest = stripped[len("--project") :].strip()
        return f" --project {shlex.quote(rest)}" if rest else ""
    return " " + shlex.quote(stripped)


def _should_use_handoff(
    latest_run: RunRecord | None,
    envelope: HandoffEnvelope | None,
) -> bool:
    """Determine whether remote `fc/state` handoff state supersedes the local `latest_run`.

    Handles:
    - Preventing stale handoffs from hijacking newer (or same-second) `RunPhase.ABORTED` runs.
    - Preferring `fc/state` when local run explicitly transitioned to `RunPhase.HANDED_OFF`.
    - Breaking 1-second ISO timestamp ties deterministically using workflow stage progression.
    """
    if envelope is None:
        return False
    if latest_run is None:
        return True

    # Local dispatch explicitly handed off to remote converge; `fc/state` is authoritative
    # regardless of 1-second timestamp boundaries or cross-host clock skew.
    if latest_run.phase == RunPhase.HANDED_OFF:
        return True

    run_dt = parse_iso_utc(latest_run.updated_at)
    env_dt = parse_iso_utc(envelope.updated_at)
    if run_dt is not None and env_dt is not None:
        if env_dt > run_dt:
            cmp = 1
        elif env_dt < run_dt:
            cmp = -1
        else:
            cmp = 0
    else:
        if envelope.updated_at > latest_run.updated_at:
            cmp = 1
        elif envelope.updated_at < latest_run.updated_at:
            cmp = -1
        else:
            cmp = 0

    # Local merged run on an unarchived/non-merged spec yields to newer or same-second handoff.
    if latest_run.phase == RunPhase.MERGED:
        return cmp >= 0

    # A stale or same-second handoff must NEVER hijack an explicit local ABORTED run.
    if latest_run.phase == RunPhase.ABORTED:
        return cmp > 0

    # Active transient or NEEDS_HUMAN local run: strictly newer wins, ties break by stage progress.
    if cmp > 0:
        return True
    if cmp < 0:
        return False

    # Exact 1-second timestamp tie (`cmp == 0`): break tie deterministically by workflow stage.
    if envelope.state == HandoffState.MERGED:
        return True
    if latest_run.stage == RunStage.DISPATCH and envelope.stage in {
        HandoffStage.HANDOFF,
        HandoffStage.CONVERGE,
        HandoffStage.DONE,
    }:
        return True
    return latest_run.stage == RunStage.CONVERGE and envelope.stage == HandoffStage.DONE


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


_MAX_BOUNDARY_PAUSE_PATHS = 20
_FULL_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")


def _has_active_grant_for_pause(latest_run: RunRecord, all_offending: list[str]) -> bool:
    """Return True iff the stored grant still has at least one non-offending approved entry."""
    grant = latest_run.boundary_approval
    if grant is None:
        return False
    if latest_run.base_sha is not None and grant.base_sha != latest_run.base_sha:
        return False
    if not grant.approved_entries:
        return False
    offending_set = set(all_offending)
    return any(entry.path not in offending_set for entry in grant.approved_entries)


def _build_boundary_pause_summary(
    *,
    latest_run: RunRecord | None,
    use_handoff: bool,
    envelope: HandoffEnvelope | None,
) -> BoundaryPauseSummary | None:
    """Build bounded read-only Gate #2 summary without ever inferring waivable=True from NULL."""
    if use_handoff and envelope is not None:
        if (
            latest_run is not None
            and latest_run.boundary_check is not None
            and envelope.head_sha is not None
            and latest_run.head_sha == envelope.head_sha
            and latest_run.phase == RunPhase.NEEDS_HUMAN
            and latest_run.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
            and not latest_run.boundary_check.passed
            and latest_run.executor_host == envelope.executor_host
        ):
            bc = latest_run.boundary_check
            all_offending = sorted({*bc.unauthorized_protected, *bc.outside_allowed})
            has_approval = _has_active_grant_for_pause(latest_run, all_offending)
            return BoundaryPauseSummary(
                run_id=latest_run.id,
                head_sha=envelope.head_sha,
                executor_host=envelope.executor_host,
                waivable=bc.waivable,
                nonwaivable_reasons=list(bc.nonwaivable_reasons),
                offending_paths=[redact_text(p) for p in all_offending[:_MAX_BOUNDARY_PAUSE_PATHS]],
                offending_count=len(all_offending),
                has_active_approval=has_approval,
                pause_digest=compute_boundary_pause_digest(latest_run),
            )
        return BoundaryPauseSummary(
            run_id="",
            head_sha=envelope.head_sha,
            executor_host=envelope.executor_host,
            waivable=False,
            nonwaivable_reasons=[BoundaryNonWaivableReason.MISSING_BOUNDARY_EVIDENCE],
            offending_paths=[],
            offending_count=0,
            has_active_approval=False,
            pause_digest=None,
        )

    if latest_run is None:
        return None

    local_bc = latest_run.boundary_check
    if local_bc is None or local_bc.passed:
        return BoundaryPauseSummary(
            run_id=latest_run.id,
            head_sha=latest_run.head_sha,
            executor_host=latest_run.executor_host,
            waivable=False,
            nonwaivable_reasons=[BoundaryNonWaivableReason.MISSING_BOUNDARY_EVIDENCE],
            offending_paths=[],
            offending_count=0,
            has_active_approval=False,
            pause_digest=None,
        )

    all_offending = sorted({*local_bc.unauthorized_protected, *local_bc.outside_allowed})
    has_approval = _has_active_grant_for_pause(latest_run, all_offending)
    return BoundaryPauseSummary(
        run_id=latest_run.id,
        head_sha=latest_run.head_sha,
        executor_host=latest_run.executor_host,
        waivable=local_bc.waivable,
        nonwaivable_reasons=list(local_bc.nonwaivable_reasons),
        offending_paths=[redact_text(p) for p in all_offending[:_MAX_BOUNDARY_PAUSE_PATHS]],
        offending_count=len(all_offending),
        has_active_approval=has_approval,
        pause_digest=compute_boundary_pause_digest(latest_run),
    )


def project_spec_views(
    specs: list[SpecContract],
    *,
    latest_runs_by_spec: dict[str, RunRecord],
    run_counts_by_spec: dict[str, int],
    spec_updated_by_id: dict[str, str],
    spec_controls_by_spec: dict[str, SpecControls] | None = None,
    cli_project_flag: str = "",
    default_branch: str | None = None,
    handoff_envelopes: dict[str, HandoffEnvelope] | None = None,
    include_body: bool = True,
    handoff_mode: str = "none",
    local_host_id: str | None = None,
    research_managed_ids: Collection[str] | None = None,
) -> list[SpecView]:
    """Pure projection joining `specs`, local runs, and remote `fc/state` handoff envelopes."""
    if not specs:
        return []

    specs = [_project_review_gate_status(spec) for spec in specs]

    safe_project_flag = _sanitize_cli_project_flag(cli_project_flag)
    envelope_map: dict[str, HandoffEnvelope] = {}
    if handoff_envelopes:
        for key, env in handoff_envelopes.items():
            envelope_map[key.strip().upper()] = env
    controls_map: dict[str, SpecControls] = {}
    if spec_controls_by_spec:
        for key, ctrl in spec_controls_by_spec.items():
            controls_map[key.strip().upper()] = ctrl

    managed_research_ids = {sid.strip().upper() for sid in (research_managed_ids or ())}
    by_id = {spec.id: spec for spec in specs}
    dependents_map: dict[str, list[str]] = {spec.id: [] for spec in specs}
    promos_by_source: dict[str, list[SpecContract]] = {}
    members_by_branch: dict[str, list[SpecContract]] = {}
    for spec in specs:
        for dep_id in spec.depends_on:
            if dep_id in dependents_map:
                dependents_map[dep_id].append(spec.id)
        is_research_item = (
            spec.research is not None or spec.id.strip().upper() in managed_research_ids
        )
        if spec.status != SpecStatus.CLOSED and not is_research_item:
            members_by_branch.setdefault(spec.target_branch, []).append(spec)
            if spec.is_promotion and spec.promote_from is not None:
                promos_by_source.setdefault(spec.promote_from, []).append(spec)

    # First pass: determine per-spec effective status & handoff selection so downstream
    # landed/promotion calculations see `HandoffState.MERGED` consistently.
    effective_by_id: dict[str, tuple[SpecStatus, bool, HandoffEnvelope | None]] = {}
    for spec in specs:
        spec_key = spec.id.strip().upper()
        latest_run = latest_runs_by_spec.get(spec_key)
        envelope = envelope_map.get(spec_key)

        use_handoff = False
        if spec.archived or spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED}:
            effective_status = spec.status
        else:
            use_handoff = _should_use_handoff(latest_run, envelope)
            if use_handoff and envelope is not None:
                if envelope.state in _ACTIVE_HANDOFF_STATES:
                    effective_status = SpecStatus.ACTIVE
                elif envelope.state == HandoffState.NEEDS_HUMAN:
                    effective_status = SpecStatus.NEEDS_HUMAN
                elif envelope.state == HandoffState.MERGED:
                    effective_status = SpecStatus.MERGED
                else:
                    effective_status = spec.status
            elif latest_run is not None and latest_run.phase.is_transient:
                effective_status = SpecStatus.ACTIVE
            elif latest_run is not None and latest_run.phase == RunPhase.NEEDS_HUMAN:
                effective_status = SpecStatus.NEEDS_HUMAN
            else:
                effective_status = spec.status

        effective_by_id[spec.id] = (effective_status, use_handoff, envelope)

    def _effective_status(item: SpecContract) -> SpecStatus:
        return effective_by_id[item.id][0]

    def _match_promotion(item: SpecContract) -> SpecContract | None:
        candidates = [
            promo for promo in promos_by_source.get(item.target_branch, []) if promo.id != item.id
        ]
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]

        active_candidates = [
            promo
            for promo in candidates
            if not promo.archived and _effective_status(promo) != SpecStatus.MERGED
        ]
        merged_candidates = [
            promo for promo in candidates if _effective_status(promo) == SpecStatus.MERGED
        ]
        if _effective_status(item) == SpecStatus.MERGED:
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
        if _effective_status(item) != SpecStatus.MERGED:
            return False
        if default_branch is not None and item.target_branch == default_branch:
            return True
        seen = set(visited) if visited is not None else set()
        if item.id in seen:
            return False
        seen.add(item.id)
        promo = _match_promotion(item)
        if promo is None or _effective_status(promo) != SpecStatus.MERGED:
            return False
        if default_branch is None:
            return True
        return _has_landed_on_default(promo, seen)

    views: list[SpecView] = []
    for spec in specs:
        spec_key = spec.id.strip().upper()
        latest_run = latest_runs_by_spec.get(spec_key)
        runs_count = run_counts_by_spec.get(spec_key, 0)
        effective_status, use_handoff, envelope = effective_by_id[spec.id]
        quoted_spec = shlex.quote(spec.id)

        unmet = [
            dep_id
            for dep_id in spec.depends_on
            if dep_id not in by_id or _effective_status(by_id[dep_id]) != SpecStatus.MERGED
        ]
        pending_merge_after = [
            ma_id
            for ma_id in spec.merge_after
            if ma_id not in by_id or _effective_status(by_id[ma_id]) != SpecStatus.MERGED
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
                1 for member in members if _effective_status(member) == SpecStatus.MERGED
            )
            pending_branch_specs = [
                member.id for member in members if _effective_status(member) != SpecStatus.MERGED
            ]
            if spec.wait_for_branch_specs:
                for pending_id in pending_branch_specs:
                    if pending_id not in unmet:
                        unmet.append(pending_id)

        matching_promo = _match_promotion(spec)
        promotion_spec_id = matching_promo.id if matching_promo is not None else None

        landed_on_default_branch = effective_status == SpecStatus.MERGED and _has_landed_on_default(
            spec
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
            suggested_cli = f"forgecruise spec approve {quoted_spec}{safe_project_flag}"
        elif effective_status == SpecStatus.NEEDS_HUMAN:
            if use_handoff and envelope is not None and envelope.state == HandoffState.NEEDS_HUMAN:
                active_gate = envelope.gate
                gate_reason = envelope.reason
                if active_gate == NeedsHumanGate.AWAITING_PR_APPROVAL:
                    if spec.kind == SpecKind.SPIKE:
                        suggested_cli = (
                            f"forgecruise spec convert {quoted_spec} --to feat{safe_project_flag}"
                        )
                    else:
                        suggested_cli = f"forgecruise pr approve {quoted_spec}{safe_project_flag}"
                elif active_gate == NeedsHumanGate.SPEC_REVIEW_REQUIRED:
                    suggested_cli = f"forgecruise spec approve {quoted_spec}{safe_project_flag}"
                elif active_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED:
                    suggested_cli = f"forgecruise research show {quoted_spec}{safe_project_flag}"
                else:
                    suggested_cli = f"forgecruise run retry {quoted_spec}{safe_project_flag}"
            elif latest_run is not None:
                active_gate = latest_run.needs_human_gate
                gate_reason = latest_run.status_reason
                suggested_cli = latest_run.suggested_cli
                if suggested_cli is None:
                    if active_gate == NeedsHumanGate.AWAITING_PR_APPROVAL:
                        if spec.kind == SpecKind.SPIKE:
                            suggested_cli = (
                                f"forgecruise spec convert {quoted_spec} "
                                f"--to feat{safe_project_flag}"
                            )
                        else:
                            suggested_cli = (
                                f"forgecruise pr approve {quoted_spec}{safe_project_flag}"
                            )
                    elif active_gate == NeedsHumanGate.SPEC_REVIEW_REQUIRED:
                        suggested_cli = f"forgecruise spec approve {quoted_spec}{safe_project_flag}"
                    elif active_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED:
                        suggested_cli = (
                            f"forgecruise research show {quoted_spec}{safe_project_flag}"
                        )
                    else:
                        suggested_cli = f"forgecruise run retry {quoted_spec}{safe_project_flag}"
        elif effective_status == SpecStatus.DRAFT:
            suggested_cli = f"forgecruise spec ready {quoted_spec}{safe_project_flag}"
        elif effective_status == SpecStatus.READY and not unmet:
            suggested_cli = f"forgecruise run once --spec {quoted_spec}{safe_project_flag}"

        is_live = (
            use_handoff and envelope is not None and envelope.state in _ACTIVE_HANDOFF_STATES
        ) or (
            not use_handoff
            and latest_run is not None
            and latest_run.phase.is_transient
            and effective_status == SpecStatus.ACTIVE
        )
        needs_you = (
            effective_status in {SpecStatus.REVIEW_REQUIRED, SpecStatus.NEEDS_HUMAN}
            or active_gate is not None
        )

        effective_updated_at = spec_updated_by_id.get(spec_key)
        if latest_run is not None:
            effective_updated_at = pick_newer_iso(effective_updated_at, latest_run.updated_at)
        if use_handoff and envelope is not None:
            effective_updated_at = pick_newer_iso(effective_updated_at, envelope.updated_at)
        controls = controls_map.get(spec_key)
        if controls is not None:
            effective_updated_at = pick_newer_iso(effective_updated_at, controls.updated_at)
        held = bool(controls.held) if controls is not None else False
        hold_reason = (
            redact_optional_text(controls.hold_reason) if controls is not None and held else None
        )
        held_by = redact_optional_text(controls.held_by) if controls is not None and held else None
        forced_verify_profile = (
            redact_optional_text(controls.forced_verify_profile) if controls is not None else None
        )

        boundary_pause = (
            _build_boundary_pause_summary(
                latest_run=latest_run,
                use_handoff=use_handoff,
                envelope=envelope,
            )
            if active_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
            else None
        )

        if active_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION and boundary_pause is not None:
            is_git_state = str(handoff_mode).strip().lower() != "none"
            is_local_owner = (not is_git_state and not use_handoff) or (
                local_host_id is not None
                and boundary_pause.executor_host is not None
                and boundary_pause.executor_host == local_host_id
            )
            is_remote_owned = (is_git_state or use_handoff) and not is_local_owner
            boundary_pause = boundary_pause.model_copy(update={"remote_owned": is_remote_owned})
            if is_remote_owned:
                # Non-owner hosts must never emit an executable retry command that could
                # race with the owning host resuming its retained worktree.
                host = boundary_pause.executor_host or ""
                safe_host = redact_text(host)
                host_hint = (
                    f" {safe_host}"
                    if safe_host == host and re.fullmatch(r"[A-Za-z0-9_.-]+", host)
                    else ""
                )
                suggested_cli = (
                    f"# Run on owner host{host_hint}: "
                    f"forgecruise run retry {quoted_spec}{safe_project_flag}"
                )
            elif (
                boundary_pause.waivable
                and boundary_pause.run_id
                and boundary_pause.head_sha
                and _FULL_HEX_SHA_RE.fullmatch(boundary_pause.head_sha)
            ):
                suggested_cli = (
                    f"forgecruise run approve-boundary {quoted_spec} "
                    f"--run-id {shlex.quote(boundary_pause.run_id)} "
                    f"--sha {shlex.quote(boundary_pause.head_sha)}{safe_project_flag}"
                )
            else:
                suggested_cli = f"forgecruise run retry {quoted_spec}{safe_project_flag}"
            if boundary_pause.executor_host is not None:
                boundary_pause = boundary_pause.model_copy(
                    update={"executor_host": redact_text(boundary_pause.executor_host)}
                )

        base_payload = spec.model_dump()
        base_payload["status"] = effective_status
        if not include_body:
            base_payload["body_markdown"] = ""

        views.append(
            SpecView(
                **base_payload,
                dependents=sorted(dependents_map.get(spec.id, [])),
                unmet_dependencies=unmet,
                pending_merge_after=pending_merge_after,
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
                executor_host=redact_optional_text(executor_host),
                dispatch_error_excerpt=dispatch_error_excerpt,
                handoff=(
                    redact_handoff_envelope(projected_handoff)
                    if projected_handoff is not None
                    else None
                ),
                is_live=is_live,
                needs_you=needs_you,
                project_default_branch=default_branch,
                boundary_pause=boundary_pause,
                held=held,
                hold_reason=hold_reason,
                held_by=held_by,
                forced_verify_profile=forced_verify_profile,
            )
        )
    return views


def _fetch_spec_controls_readonly(
    store: RuntimeStore,
    specs: Sequence[SpecContract],
) -> dict[str, SpecControls]:
    """Batch-load `spec_controls` in O(1) SQL queries, degrading cleanly on v7 `mode=ro` DBs."""
    conn = getattr(store, "_conn", None)
    lock = getattr(store, "_lock", None)
    if conn is not None and lock is not None:
        with lock:
            try:
                rows = conn.execute(
                    """
                    SELECT spec_id, held, hold_reason, held_by, forced_verify_profile, updated_at
                    FROM spec_controls
                    """
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return {}
                raise
        controls_by_spec: dict[str, SpecControls] = {}
        for row in rows:
            item = SpecControls(
                spec_id=str(row["spec_id"]),
                held=bool(row["held"]),
                hold_reason=row["hold_reason"],
                held_by=row["held_by"],
                forced_verify_profile=row["forced_verify_profile"],
                updated_at=str(row["updated_at"]),
            )
            controls_by_spec[item.spec_id] = item
        return controls_by_spec

    getter = getattr(store, "get_spec_controls", None)
    if not callable(getter):
        return {}
    fallback_controls: dict[str, SpecControls] = {}
    for spec in specs:
        try:
            item = getter(spec.id)
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return {}
            raise
        if isinstance(item, SpecControls):
            fallback_controls[item.spec_id] = item
    return fallback_controls


def build_spec_views(
    store: RuntimeStore,
    specs: list[SpecContract],
    *,
    cli_project_flag: str = "",
    default_branch: str | None = None,
    handoff_envelopes: dict[str, HandoffEnvelope] | None = None,
    include_body: bool = True,
    handoff_mode: str = "none",
    local_host_id: str | None = None,
    research_managed_ids: Collection[str] | None = None,
) -> list[SpecView]:
    """Load run & spec metadata from `store` and project enriched read-only `SpecView` records."""
    if not specs:
        return []
    bundle_fn = getattr(store, "fetch_spec_projection_bundle", None)
    if callable(bundle_fn):
        (
            latest_runs_by_spec,
            run_counts_by_spec,
            spec_updated_by_id,
            research_managed_ids,
        ) = bundle_fn()
    else:
        latest_runs_by_spec, run_counts_by_spec, spec_updated_by_id = (
            store.fetch_spec_projection_inputs()
        )
        research_managed_ids = set()
    spec_controls_by_spec = _fetch_spec_controls_readonly(store, specs)
    return project_spec_views(
        specs,
        latest_runs_by_spec=latest_runs_by_spec,
        run_counts_by_spec=run_counts_by_spec,
        spec_updated_by_id=spec_updated_by_id,
        spec_controls_by_spec=spec_controls_by_spec,
        cli_project_flag=cli_project_flag,
        default_branch=default_branch,
        handoff_envelopes=handoff_envelopes,
        include_body=include_body,
        handoff_mode=handoff_mode,
        local_host_id=local_host_id,
        research_managed_ids=research_managed_ids,
    )


def compute_pending_backports(specs: Sequence[SpecContract]) -> list[PendingBackport]:
    """Compute pending backports purely from active + archived Git Spec contracts.

    Only `MERGED` source Specs with `backport_targets` produce pending backports, and a
    `(source_spec_id, target_branch)` pair is cleared ONLY when a matching backport Spec
    (`backport_of == source.id` and `target_branch == target`) is itself `MERGED`.
    """
    if not specs:
        return []

    merged_pairs: set[tuple[str, str]] = set()
    in_progress_by_pair: dict[tuple[str, str], list[str]] = {}

    for item in specs:
        if item.backport_of is None:
            continue
        pair = (item.backport_of.strip().upper(), item.target_branch)
        if item.status == SpecStatus.MERGED:
            merged_pairs.add(pair)
        elif item.status != SpecStatus.CLOSED:
            in_progress_by_pair.setdefault(pair, []).append(item.id)

    pending: list[PendingBackport] = []
    for source in sorted(specs, key=lambda item: item.id):
        if source.status != SpecStatus.MERGED or not source.backport_targets:
            continue
        for target_branch in source.backport_targets:
            if target_branch == source.target_branch:
                continue
            pair = (source.id.strip().upper(), target_branch)
            if pair in merged_pairs:
                continue
            pending.append(
                PendingBackport(
                    source_spec_id=source.id,
                    source_title=source.title,
                    source_kind=source.kind,
                    source_branch=source.target_branch,
                    target_branch=target_branch,
                    in_progress_spec_ids=sorted(set(in_progress_by_pair.get(pair, ()))),
                )
            )

    pending.sort(key=lambda item: (item.source_spec_id, item.target_branch))
    return pending


# ----------------------------------------------------------------------
# Uniform Secret Redaction (HTTP / SSE / CLI)
# ----------------------------------------------------------------------

_SECRET_TOKEN_RE = re.compile(
    r"(?:"
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
    r"|PRIVATE-TOKEN:\s*\S+"
    r"|(?<!\bwithout\s)Authorization:\s*\S+(?:\s+\S+)?"
    r"|(?-i:Bearer)\s+[A-Za-z0-9._\-+/=]{6,}"
    r"|\bBasic\s+(?-i:(?=[A-Za-z0-9+/]*[0-9A-Z+/=]))(?-i:[a-zA-Z0-9+/]{6,}={0,2})"
    r"|gh[pousr]_[A-Za-z0-9_]{10,}"
    r"|github_pat_[A-Za-z0-9_]{10,}"
    r"|gl(?:pat|rt|dt|cbt|oas|ft)-[A-Za-z0-9_\-]{6,}"
    r"|ATBB[A-Za-z0-9_\-]{6,}"
    r"|ATCTT[A-Za-z0-9_\-=]{6,}"
    r"|BBDC-[A-Za-z0-9_\-]{6,}"
    r"|\bsk-(?:proj-)?[A-Za-z0-9_\-]{20,}\b"
    r"|\bAIza[0-9A-Za-z_-]{35}"
    r"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"
    r")",
    re.IGNORECASE,
)
_URL_USERINFO_RE = re.compile(r"(https?|ssh)://([^/\s]+)@", re.IGNORECASE)


def redact_text(raw: str) -> str:
    """Uniformly redact tokens, private keys, and URL-embedded credentials from text."""
    if not raw:
        return raw
    cleaned = _SECRET_TOKEN_RE.sub("[REDACTED]", raw)
    cleaned = _URL_USERINFO_RE.sub(
        lambda m: m.group() if m.group().lower() == "ssh://git@" else f"{m.group(1)}://[REDACTED]@",
        cleaned,
    )
    return cleaned


def redact_optional_text(raw: str | None) -> str | None:
    """Redact an optional string while preserving None."""
    if raw is None:
        return None
    return redact_text(raw)


def redact_repo_url(repo_url: str | None) -> str | None:
    """Redact any embedded credentials (`user:pass@` or `token@`) in a Git repository URL."""
    if repo_url is None:
        return None
    return redact_text(repo_url)


def redact_payload(value: Any) -> Any:
    """Recursively redact secrets inside JSON-serializable payloads."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: redact_payload(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_payload(v) for v in value]
    return value


def redact_handoff_envelope(env: HandoffEnvelope) -> HandoffEnvelope:
    """Return a copy of `env` with secrets redacted in diagnostic excerpts and reasons."""
    return env.model_copy(
        update={
            "executor_host": redact_text(env.executor_host),
            "reason": redact_text(env.reason),
            "verify_profile": redact_optional_text(env.verify_profile),
            "error_excerpt": redact_text(env.error_excerpt),
            "pr_url": redact_optional_text(env.pr_url),
        }
    )


def redact_path_boundary_check(check: PathBoundaryCheck) -> PathBoundaryCheck:
    """Return a copy of `check` with secrets redacted across reason and path diagnostics."""
    return check.model_copy(
        update={
            "reason": redact_text(check.reason),
            "changed_files": [redact_text(p) for p in check.changed_files],
            "unauthorized_protected": [redact_text(p) for p in check.unauthorized_protected],
            "outside_allowed": [redact_text(p) for p in check.outside_allowed],
            "advisory_outside_allowed": [redact_text(p) for p in check.advisory_outside_allowed],
            "added_test_files": [redact_text(p) for p in check.added_test_files],
            "modified_or_deleted_test_files": [
                redact_text(p) for p in check.modified_or_deleted_test_files
            ],
            "verification_control_files": [
                redact_text(p) for p in check.verification_control_files
            ],
            "file_statuses": [
                st.model_copy(update={"path": redact_text(st.path)}) for st in check.file_statuses
            ],
        }
    )


def redact_boundary_pause_summary(pause: BoundaryPauseSummary) -> BoundaryPauseSummary:
    """Return a copy of `pause` with secrets redacted across host and offending paths."""
    return pause.model_copy(
        update={
            "executor_host": redact_optional_text(pause.executor_host),
            "offending_paths": [redact_text(p) for p in pause.offending_paths],
        }
    )


def redact_research_contract(contract: ResearchContract) -> ResearchContract:
    """Return a copy of `contract` with secrets redacted across all free-form text fields."""
    task = contract.task
    if isinstance(task, DiscoveryTask):
        redacted_task: DiscoveryTask | OptimizationTask | FeasibilityTask = task.model_copy(
            update={"decision_blocked": redact_text(task.decision_blocked)}
        )
    elif isinstance(task, FeasibilityTask):
        redacted_task = task.model_copy(
            update={
                "baseline_h0": redact_text(task.baseline_h0),
                "intervention_h1": redact_text(task.intervention_h1),
                "falsifier": redact_text(task.falsifier),
            }
        )
    else:
        redacted_task = task.model_copy(update={"unit": redact_text(task.unit)})
    return contract.model_copy(
        update={
            "question": redact_text(contract.question),
            "task": redacted_task,
        }
    )


def redact_spec_view(view: SpecView) -> SpecView:
    """Return a copy of `view` with secrets redacted from gate/handoff diagnostic fields."""
    return view.model_copy(
        update={
            "gate_reason": redact_text(view.gate_reason),
            "suggested_cli": redact_optional_text(view.suggested_cli),
            "executor_host": redact_optional_text(view.executor_host),
            "verify_cmd": redact_optional_text(view.verify_cmd),
            "fast_verify_cmd": redact_optional_text(view.fast_verify_cmd),
            "title": redact_text(view.title),
            "body_markdown": redact_text(view.body_markdown),
            "dispatch_error_excerpt": redact_optional_text(view.dispatch_error_excerpt),
            "pr_url": redact_optional_text(view.pr_url),
            "handoff": redact_handoff_envelope(view.handoff) if view.handoff is not None else None,
            "boundary_pause": (
                redact_boundary_pause_summary(view.boundary_pause)
                if view.boundary_pause is not None
                else None
            ),
            "research": (
                redact_research_contract(view.research) if view.research is not None else None
            ),
            "hold_reason": redact_optional_text(view.hold_reason),
            "held_by": redact_optional_text(view.held_by),
            "forced_verify_profile": redact_optional_text(view.forced_verify_profile),
        }
    )


def _redacted_run_fields(run: RunRecord) -> dict[str, Any]:
    grant = run.boundary_approval
    return {
        "executor_host": redact_optional_text(run.executor_host),
        "changed_files": [redact_text(path) for path in run.changed_files],
        "boundary_approval": grant.model_copy(
            update={
                "approved_entries": [
                    entry.model_copy(update={"path": redact_text(entry.path)})
                    for entry in grant.approved_entries
                ]
            }
        )
        if grant
        else None,
        "boundary_check": redact_path_boundary_check(run.boundary_check)
        if run.boundary_check
        else None,
    }


def redact_run_record(run: RunRecord) -> RunRecord:
    """Return a copy of `run` with secrets redacted from reason, boundary, and URL fields."""
    return run.model_copy(
        update={
            "status_reason": redact_text(run.status_reason),
            "pr_url": redact_optional_text(run.pr_url),
            **_redacted_run_fields(run),
        }
    )


def redact_code_anchor(anchor: CodeAnchor) -> CodeAnchor:
    """Return a copy of `anchor` with secrets redacted from its quoted snippet."""
    return anchor.model_copy(update={"quote": redact_text(anchor.quote)})


def redact_review_finding(finding: ReviewFinding) -> ReviewFinding:
    """Return a copy of `finding` with secrets redacted across text and anchor quotes."""
    return finding.model_copy(
        update={
            "title": redact_text(finding.title),
            "detail": redact_text(finding.detail),
            "evidence_trace": redact_text(finding.evidence_trace),
            "disposition_reason": redact_text(finding.disposition_reason),
            "changed_anchor": (
                redact_code_anchor(finding.changed_anchor)
                if finding.changed_anchor is not None
                else None
            ),
            "impact_anchor": (
                redact_code_anchor(finding.impact_anchor)
                if finding.impact_anchor is not None
                else None
            ),
        }
    )


def redact_ledger_resolution(resolution: LedgerResolutionVerdict) -> LedgerResolutionVerdict:
    """Return a copy of `resolution` with secrets redacted across rationale, details & anchors."""
    return resolution.model_copy(
        update={
            "rationale": redact_text(resolution.rationale),
            "still_blocking_detail": redact_optional_text(resolution.still_blocking_detail),
            "anchors": [redact_code_anchor(anchor) for anchor in resolution.anchors],
        }
    )


def redact_run_detail(detail: RunDetail) -> RunDetail:
    """Return a copy of `detail` with secrets redacted from steps, findings, and reasons."""
    steps = [
        step.model_copy(
            update={
                "summary": redact_text(step.summary),
                "output_excerpt": redact_text(step.output_excerpt),
                "diff_excerpt": redact_text(step.diff_excerpt),
            }
        )
        for step in detail.steps
    ]
    findings = [redact_review_finding(finding) for finding in detail.findings]
    return detail.model_copy(
        update={
            "status_reason": redact_text(detail.status_reason),
            "pr_url": redact_optional_text(detail.pr_url),
            **_redacted_run_fields(detail),
            "steps": steps,
            "findings": findings,
        }
    )


def redact_runtime_event(event: RuntimeEvent) -> RuntimeEvent:
    """Return a copy of `event` with secrets redacted from message and payload."""
    return event.model_copy(
        update={
            "message": redact_text(event.message),
            "payload": redact_payload(event.payload),
        }
    )


def redact_lesson(lesson: Lesson) -> Lesson:
    return lesson.model_copy(
        update={
            "title": redact_text(lesson.title),
            "cue": redact_text(lesson.cue),
            "guidance": redact_text(lesson.guidance),
            "counterexample": redact_text(lesson.counterexample),
            "promotion_target": redact_optional_text(lesson.promotion_target),
            "applicability_condition": redact_optional_text(lesson.applicability_condition),
            "path_globs": [redact_text(g) for g in lesson.path_globs],
            "target_categories": [redact_text(c) for c in lesson.target_categories],
            "target_cluster_keys": [redact_text(k) for k in lesson.target_cluster_keys],
        }
    )


def redact_lesson_health_summary(summary: LessonHealthSummary) -> LessonHealthSummary:
    """Return a copy of `summary` with secrets redacted from free-form metadata fields."""
    return summary.model_copy(
        update={
            "project_id": redact_optional_text(summary.project_id),
            "unmatched_globs": [redact_text(g) for g in summary.unmatched_globs],
        }
    )


def redact_cluster_evidence(evidence: ClusterEvidence) -> ClusterEvidence:
    """Return a copy of `evidence` with secrets redacted from summary and excerpt."""
    return evidence.model_copy(
        update={
            "summary": redact_text(evidence.summary),
            "excerpt": redact_text(evidence.excerpt),
        }
    )


def redact_harness_snapshot(snapshot: HarnessSnapshot) -> HarnessSnapshot:
    """Return a copy of `snapshot` with secrets redacted from diagnostic text fields."""
    clusters = [
        cluster.model_copy(
            update={
                "sample_title": redact_text(cluster.sample_title),
                "sample_reason": redact_text(cluster.sample_reason),
                "latest_evidence": [
                    redact_cluster_evidence(item) for item in cluster.latest_evidence
                ],
            }
        )
        for cluster in snapshot.clusters
    ]
    suggestions = [
        sug.model_copy(
            update={
                "title": redact_text(sug.title),
                "evidence": redact_text(sug.evidence),
                "action_hint": redact_text(sug.action_hint),
                "cli_command": redact_text(sug.cli_command),
            }
        )
        for sug in snapshot.suggestions
    ]
    return snapshot.model_copy(
        update={
            "clusters": clusters,
            "suggestions": suggestions,
            "lessons": [redact_lesson(item) for item in snapshot.lessons],
            "lesson_health": [
                redact_lesson_health_summary(item) for item in snapshot.lesson_health
            ],
        }
    )


# ----------------------------------------------------------------------
# Shared Strictly Read-Only Query Helpers (CLI + HTTP API Parity)
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class ReadOnlyStoreResult:
    """Outcome of opening a project SQLite database strictly in `mode=ro`."""

    store: RuntimeStore | None
    status: str  # "ok" | "missing" | "migration_required" | "error"
    error: str | None = None


@dataclass(frozen=True)
class HandoffSnapshotResult:
    """Read-only pinned-OID `fc/state` snapshot and honest freshness metadata."""

    envelopes: dict[str, HandoffEnvelope]
    snapshot_at: str | None
    freshness: str  # "disabled" | "local_ref" | "empty" | "unavailable"


def open_readonly_runtime_store(db_path: Path) -> ReadOnlyStoreResult:
    """Open `db_path` strictly in `mode=ro` without creating files or running DDL."""
    from forgecruise.store import LATEST_SCHEMA_VERSION, RuntimeStore

    if not db_path.is_file():
        return ReadOnlyStoreResult(store=None, status="missing", error=None)

    store: RuntimeStore | None = None
    try:
        store = RuntimeStore(db_path, read_only=True)
        version = store.schema_version()
        if version < LATEST_SCHEMA_VERSION:
            store.close()
            return ReadOnlyStoreResult(
                store=None,
                status="migration_required",
                error=(
                    f"Runtime database {db_path.name} is at schema v{version} "
                    f"(requires v{LATEST_SCHEMA_VERSION}); run a mutating CLI command to migrate."
                ),
            )
        # Lightweight sanity check that core tables are readable on corrupt/empty files.
        store.latest_event_id()
        return ReadOnlyStoreResult(store=store, status="ok", error=None)
    except (sqlite3.Error, OSError, ValueError) as exc:
        if store is not None:
            with contextlib.suppress(Exception):
                store.close()
        return ReadOnlyStoreResult(store=None, status="error", error=str(exc))


def load_handoff_envelopes_readonly(
    ctx: WorkspaceContext,
    cfg: ProjectConfig | None = None,
) -> HandoffSnapshotResult:
    """Read `fc/state` envelopes strictly via pinned-OID `read_envelopes_snapshot()`."""
    from forgecruise.config import HandoffMode, WorkspaceMode
    from forgecruise.handoff import GitStateChannel, HandoffError

    effective_cfg = cfg if cfg is not None else ctx.config
    if effective_cfg.handoff_mode != HandoffMode.GIT_STATE:
        return HandoffSnapshotResult(envelopes={}, snapshot_at=None, freshness="disabled")

    channel = GitStateChannel(
        ctx.workspace_root,
        handoff_branch=effective_cfg.handoff_branch,
        single_repo=(ctx.mode == WorkspaceMode.SINGLE_REPO),
    )
    project_filter = ctx.project_id if ctx.mode == WorkspaceMode.MULTI_PROJECT else None
    try:
        envelopes = channel.read_envelopes_snapshot(project_id=project_filter)
    except HandoffError:
        return HandoffSnapshotResult(envelopes={}, snapshot_at=None, freshness="unavailable")

    if not envelopes:
        return HandoffSnapshotResult(envelopes={}, snapshot_at=None, freshness="empty")

    by_id: dict[str, HandoffEnvelope] = {}
    newest_ts: str | None = None
    for item in envelopes:
        by_id[item.spec_id.upper()] = item
        newest_ts = pick_newer_iso(newest_ts, item.updated_at)
    return HandoffSnapshotResult(envelopes=by_id, snapshot_at=newest_ts, freshness="local_ref")


def matches_owner_filter(spec_owner: str | None, target_owner: str | None) -> bool:
    """Case-insensitive owner match helper shared by CLI and HTTP API."""
    if target_owner is None or not target_owner.strip():
        return True
    return spec_owner is not None and spec_owner.strip().lower() == target_owner.strip().lower()


def read_project_specs(
    ctx: WorkspaceContext, errors: list[str] | None = None
) -> list[SpecContract]:
    from forgecruise.specs import FilesystemSpecStore

    try:
        return FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root).list_specs(
            include_archived=True
        )
    except (OSError, ValueError) as exc:
        if errors is not None:
            errors.append(f"Cannot read Spec contracts ({type(exc).__name__})")
        return []


def query_project_spec_views(
    ctx: WorkspaceContext,
    *,
    cfg: ProjectConfig | None = None,
    store: RuntimeStore | None = None,
    specs: list[SpecContract] | None = None,
    handoff_envelopes: dict[str, HandoffEnvelope] | None = None,
    include_body: bool = True,
    include_archived: bool = True,
    owner: str | None = None,
    target_branch: str | None = None,
    redact: bool = True,
    runtime_errors: list[str] | None = None,
) -> list[SpecView]:
    """Unified strictly read-only SpecView query shared by CLI and HTTP API."""
    effective_cfg = cfg if cfg is not None else ctx.config
    all_specs = specs if specs is not None else read_project_specs(ctx, runtime_errors)
    resolved_envelopes = (
        handoff_envelopes
        if handoff_envelopes is not None
        else load_handoff_envelopes_readonly(ctx, effective_cfg).envelopes
    )

    views: list[SpecView] | None = None
    if store is not None:
        try:
            views = build_spec_views(
                store,
                all_specs,
                cli_project_flag=ctx.cli_project_flag,
                default_branch=effective_cfg.default_branch,
                handoff_envelopes=resolved_envelopes,
                include_body=include_body,
                handoff_mode=effective_cfg.handoff_mode.value,
                local_host_id=effective_cfg.resolved_host_id(),
            )
        except (sqlite3.Error, ValueError, TypeError, IndexError, KeyError) as exc:
            # JSONDecodeError and Pydantic ValidationError both derive from ValueError.
            if runtime_errors is not None:
                runtime_errors.append(f"Cannot read runtime projection ({type(exc).__name__})")
            views = None
    if views is None:
        views = project_spec_views(
            all_specs,
            latest_runs_by_spec={},
            run_counts_by_spec={},
            spec_updated_by_id={},
            cli_project_flag=ctx.cli_project_flag,
            default_branch=effective_cfg.default_branch,
            handoff_envelopes=resolved_envelopes,
            include_body=include_body,
            handoff_mode=effective_cfg.handoff_mode.value,
            local_host_id=effective_cfg.resolved_host_id(),
        )

    if ctx.project_id is not None:
        views = [view.model_copy(update={"project_id": ctx.project_id}) for view in views]
    if not include_archived:
        views = [view for view in views if not view.archived]
    clean_owner = owner.strip() if owner and owner.strip() else None
    if clean_owner is not None:
        views = [view for view in views if matches_owner_filter(view.owner, clean_owner)]
    clean_branch = target_branch.strip() if target_branch and target_branch.strip() else None
    if clean_branch is not None:
        views = [
            view
            for view in views
            if view.target_branch == clean_branch or view.promote_from == clean_branch
        ]
    if redact:
        views = [redact_spec_view(view) for view in views]
    return views


LEGACY_RETRY_SUPERSEDED_REASON = "Superseded by human retry."
RETRY_SUPERSEDED_SUFFIX = " (superseded by human retry)"

_HARNESS_EVENT_TYPES: tuple[str, ...] = (
    "review.skeptic_verified",
    "review.skeptic_skipped",
    "review.coverage_truncated",
    "run.needs_human",
)


@dataclass(frozen=True)
class ProjectHarnessData:
    """Bounded read-only runtime inputs loaded for Harness telemetry & incident diagnostics."""

    runs: list[RunRecord]
    findings: list[ReviewFinding]
    failed_steps: list[TimelineStep]
    events: list[RuntimeEvent]
    lessons: list[Lesson]
    resolved_spec_ids: set[str]
    merged_spec_ids: set[str]
    steps: list[TimelineStep] = field(default_factory=list)
    specs_by_id: dict[str, SpecContract] = field(default_factory=dict)
    runtime_status: str = "ok"


def load_project_harness_data(
    ctx: WorkspaceContext,
    *,
    specs: list[SpecContract] | None = None,
    store: RuntimeStore | None = None,
    owner: str | None = None,
    project_id_override: str | None = None,
    include_steps: bool = True,
    include_lessons: bool = True,
    runtime_status: str | None = None,
) -> ProjectHarnessData:
    """Fetch scoped runs, chunked findings/steps/events in `mode=ro` with zero full-table scans."""
    from forgecruise.harness.lessons import FilesystemLessonStore

    effective_project_id = (
        project_id_override if project_id_override is not None else ctx.project_id
    )
    all_specs = read_project_specs(ctx) if specs is None else specs
    specs_by_id = {spec.id: spec for spec in all_specs}
    resolved_spec_ids = {
        spec.id for spec in all_specs if spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED}
    }
    merged_spec_ids = {spec.id for spec in all_specs if spec.status == SpecStatus.MERGED}

    clean_owner = owner.strip() if owner and owner.strip() else None
    runs: list[RunRecord] = []
    findings: list[ReviewFinding] = []
    steps: list[TimelineStep] = []
    failed_steps: list[TimelineStep] = []
    events: list[RuntimeEvent] = []
    eff_runtime_status = (
        runtime_status if runtime_status is not None else ("ok" if store is not None else "missing")
    )

    if store is not None:
        try:
            if clean_owner is not None:
                matching_ids = sorted(
                    {spec.id for spec in all_specs if matches_owner_filter(spec.owner, clean_owner)}
                )
                raw_runs = store.list_runs(spec_ids=matching_ids) if matching_ids else []
            else:
                raw_runs = store.list_runs()

            runs = [
                (
                    run.model_copy(update={"project_id": effective_project_id})
                    if effective_project_id is not None
                    else run
                )
                for run in raw_runs
            ]
            scoped_run_ids = [run.id for run in runs]
            if scoped_run_ids:
                raw_findings = store.list_findings_for_runs(
                    scoped_run_ids,
                    include_details=False,
                )
                findings = [
                    (
                        f.model_copy(update={"project_id": effective_project_id})
                        if effective_project_id is not None
                        else f
                    )
                    for f in raw_findings
                ]
                if include_steps:
                    steps = store.list_steps_for_runs(
                        scoped_run_ids,
                        include_excerpts=False,
                    )
                    failed_steps = [step for step in steps if step.status == StepStatus.FAILED]
                raw_events = store.list_events_by_types(
                    _HARNESS_EVENT_TYPES,
                    run_ids=scoped_run_ids,
                )
                events = [
                    (
                        ev.model_copy(update={"project_id": effective_project_id})
                        if effective_project_id is not None
                        else ev
                    )
                    for ev in raw_events
                ]
        except (sqlite3.Error, ValueError, TypeError, IndexError, KeyError):
            runs = []
            findings = []
            steps = []
            failed_steps = []
            events = []
            eff_runtime_status = "error"

    lessons: list[Lesson] = []
    if include_lessons:
        lesson_store = FilesystemLessonStore(ctx.lessons_dir, tx_dir=ctx.state_dir)
        raw_lessons = lesson_store.list_lessons(strict=False)
        lessons = [
            (
                lesson.model_copy(update={"project_id": effective_project_id})
                if effective_project_id is not None
                else lesson
            )
            for lesson in raw_lessons
        ]

    return ProjectHarnessData(
        runs=runs,
        findings=findings,
        failed_steps=failed_steps,
        events=events,
        lessons=lessons,
        resolved_spec_ids=resolved_spec_ids,
        merged_spec_ids=merged_spec_ids,
        steps=steps,
        specs_by_id=specs_by_id,
        runtime_status=eff_runtime_status,
    )


def hydrate_cluster_evidence_excerpts(
    store: RuntimeStore | None,
    clusters: list[FailureCluster],
    *,
    max_chars: int = 400,
) -> list[FailureCluster]:
    """Fetch bounded redacted `output_excerpt` ONLY for selected `latest_evidence` step IDs."""
    if store is None or not clusters:
        return clusters

    selected_step_ids: list[str] = []
    seen: set[str] = set()
    for cluster in clusters:
        for ev in cluster.latest_evidence:
            if ev.step_id and ev.step_id not in seen:
                seen.add(ev.step_id)
                selected_step_ids.append(ev.step_id)

    if not selected_step_ids:
        return clusters

    try:
        excerpts_by_step = store.get_step_excerpts(selected_step_ids, max_chars=max_chars)
    except (sqlite3.Error, ValueError, TypeError):
        return clusters

    if not excerpts_by_step:
        return clusters

    hydrated: list[FailureCluster] = []
    for cluster in clusters:
        updated_evidence: list[ClusterEvidence] = []
        changed = False
        for ev in cluster.latest_evidence:
            if ev.step_id and excerpts_by_step.get(ev.step_id):
                updated_evidence.append(
                    ev.model_copy(update={"excerpt": excerpts_by_step[ev.step_id]})
                )
                changed = True
            else:
                updated_evidence.append(ev)
        hydrated.append(
            cluster.model_copy(update={"latest_evidence": updated_evidence}) if changed else cluster
        )
    return hydrated


def resolve_lesson_evidence_scope(
    *,
    runtime_status: str,
    owner: str | None,
) -> Literal["project", "owner_filtered", "unavailable"]:
    """Map runtime store status and optional owner filter to honest `evidence_scope`."""
    if runtime_status != "ok":
        return "unavailable"
    if owner is not None and owner.strip():
        return "owner_filtered"
    return "project"


def query_project_harness_snapshot(
    ctx: WorkspaceContext,
    *,
    specs: list[SpecContract] | None = None,
    store: RuntimeStore | None = None,
    owner: str | None = None,
    redact: bool = True,
    runtime_status: str | None = None,
) -> HarnessSnapshot:
    """Unified strictly read-only HarnessSnapshot query shared by CLI and HTTP API."""
    from forgecruise.engine._helpers import resolve_effective_runner_identity
    from forgecruise.harness.diagnostics import build_harness_snapshot

    data = load_project_harness_data(
        ctx,
        specs=specs,
        store=store,
        owner=owner,
        include_steps=True,
        include_lessons=True,
        runtime_status=runtime_status,
    )
    coding_identity = resolve_effective_runner_identity(ctx.config, "coding")
    review_identity = resolve_effective_runner_identity(ctx.config, "review")
    evidence_scope = resolve_lesson_evidence_scope(
        runtime_status=data.runtime_status,
        owner=owner,
    )

    snapshot = build_harness_snapshot(
        runs=data.runs,
        findings=data.findings,
        lessons=data.lessons,
        steps=data.failed_steps,
        all_steps=data.steps,
        events=data.events,
        specs_by_id=data.specs_by_id,
        lesson_policy=ctx.config.lesson_policy,
        coding_identity=coding_identity,
        review_identity=review_identity,
        cli_project_flag=ctx.cli_project_flag,
        resolved_spec_ids=data.resolved_spec_ids,
        merged_spec_ids=data.merged_spec_ids,
        project_id=ctx.project_id,
        evidence_scope=evidence_scope,
    )
    hydrated_clusters = hydrate_cluster_evidence_excerpts(store, snapshot.clusters)
    snapshot = snapshot.model_copy(update={"clusters": hydrated_clusters})
    return redact_harness_snapshot(snapshot) if redact else snapshot
