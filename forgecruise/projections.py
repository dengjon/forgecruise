"""Read-only SpecView projection joining Specs, SQLite runs, and remote `fc/state` envelopes."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import sqlite3
import stat
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from forgecruise._safe_files import _parent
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
    LessonStatus,
    NeedsHumanGate,
    PathBoundaryCheck,
    PendingBackport,
    ResearchAuditSummary,
    ResearchBudgetDimensionSummary,
    ResearchBudgetLedgerSummary,
    ResearchContractSummary,
    ResearchDecisionRecord,
    ResearchDecisionSummary,
    ResearchDetailResponse,
    ResearchPortfolioSummary,
    ResearchReplaySummary,
    ResearchTrialSummary,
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
    compute_spec_sha,
)
from forgecruise.research.models import (
    DIGEST_RE,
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
    research_summaries_by_spec: dict[str, ResearchDecisionSummary] | None = None,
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
    research_map: dict[str, ResearchDecisionSummary] = {}
    if research_summaries_by_spec:
        for key, summary in research_summaries_by_spec.items():
            research_map[key.strip().upper()] = summary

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
        research_summary = research_map.get(spec_key)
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
                            research_summary.suggested_preview_cli
                            if research_summary and research_summary.suggested_preview_cli
                            else f"forgecruise research show {quoted_spec}{safe_project_flag}"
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
                research_summary=research_summary,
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
            bundle_research_ids,
        ) = bundle_fn()
        effective_research_ids: Collection[str] = (
            set(bundle_research_ids) | set(research_managed_ids)
            if research_managed_ids is not None
            else bundle_research_ids
        )
        skip_research_summary_query = len(effective_research_ids) == 0
    else:
        latest_runs_by_spec, run_counts_by_spec, spec_updated_by_id = (
            store.fetch_spec_projection_inputs()
        )
        effective_research_ids = research_managed_ids or set()
        skip_research_summary_query = False
    spec_controls_by_spec = _fetch_spec_controls_readonly(store, specs)
    research_summaries_by_spec = (
        {}
        if skip_research_summary_query
        else _fetch_research_summaries_readonly(
            store,
            specs,
            latest_runs_by_spec=latest_runs_by_spec,
            cli_project_flag=cli_project_flag,
        )
    )
    return project_spec_views(
        specs,
        latest_runs_by_spec=latest_runs_by_spec,
        run_counts_by_spec=run_counts_by_spec,
        spec_updated_by_id=spec_updated_by_id,
        spec_controls_by_spec=spec_controls_by_spec,
        research_summaries_by_spec=research_summaries_by_spec,
        cli_project_flag=cli_project_flag,
        default_branch=default_branch,
        handoff_envelopes=handoff_envelopes,
        include_body=include_body,
        handoff_mode=handoff_mode,
        local_host_id=local_host_id,
        research_managed_ids=effective_research_ids,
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
_FILE_URI_RE = re.compile(r"file:/+[^\s\"'<>)\]]+", re.IGNORECASE)
_POSIX_HOST_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])/(?:home|Users|root|tmp|var|etc|opt|srv|mnt|private|Volumes|proc|sys|workspace|workspaces|data|app|runner|builds|usr)(?:/[^\s\"'<>)\],;:]*)?"
)
_WINDOWS_HOST_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:\\[^\s\"'<>)\],;]+")

MAX_RESEARCH_DETAIL_TRIALS = 200
MAX_RESEARCH_REPORT_EXCERPT_CHARS = 4000
MAX_RESEARCH_SSE_STRING_CHARS = 1200
MAX_RESEARCH_SSE_LIST_ITEMS = 50
_VALID_RESEARCH_FINDINGS: frozenset[str] = frozenset(
    {"framed", "supported", "falsified", "inconclusive", "invalid"}
)
_ADDITIVE_BUDGET_DIMS: tuple[str, ...] = (
    "wall_seconds",
    "cpu_seconds",
    "gpu_seconds",
    "tokens",
    "trials",
    "output_bytes",
)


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


def redact_host_paths(
    raw: str,
    *,
    extra_roots: Sequence[Path | str] = (),
) -> str:
    """Replace raw server filesystem paths and `file://` URIs with `[REDACTED_PATH]`."""
    if not raw:
        return raw
    cleaned = raw
    root_tokens: list[str] = []
    for root in extra_roots:
        raw_root = str(root).strip()
        if raw_root and raw_root != "/":
            root_tokens.append(raw_root.rstrip("/"))
        try:
            resolved = str(Path(root).expanduser().resolve()).strip()
            if resolved and resolved != "/":
                root_tokens.append(resolved.rstrip("/"))
        except OSError:
            pass
    for token in sorted(set(root_tokens), key=len, reverse=True):
        if token in cleaned:
            cleaned = re.sub(
                re.escape(token) + r"(?:[/\\][^\s\"'<>)\],;:]*)?",
                "[REDACTED_PATH]",
                cleaned,
            )
    cleaned = _FILE_URI_RE.sub("[REDACTED_PATH]", cleaned)
    cleaned = _POSIX_HOST_PATH_RE.sub("[REDACTED_PATH]", cleaned)
    cleaned = _WINDOWS_HOST_PATH_RE.sub("[REDACTED_PATH]", cleaned)
    return cleaned


def redact_research_text(
    raw: str,
    *,
    extra_roots: Sequence[Path | str] = (),
) -> str:
    """Redact ALL secrets and raw server filesystem paths from research text (`LES-012`)."""
    if not raw:
        return raw
    return redact_host_paths(redact_text(raw), extra_roots=extra_roots)


def redact_optional_research_text(
    raw: str | None,
    *,
    extra_roots: Sequence[Path | str] = (),
) -> str | None:
    """Redact secrets and raw host paths from optional text while preserving None."""
    if raw is None:
        return None
    return redact_research_text(raw, extra_roots=extra_roots)


def bound_redacted_research_text(
    raw: str,
    *,
    max_chars: int = MAX_RESEARCH_REPORT_EXCERPT_CHARS,
    extra_roots: Sequence[Path | str] = (),
) -> str:
    """Redact the COMPLETE raw string BEFORE truncating so multiline secrets cannot split."""
    if not raw or max_chars <= 0:
        return ""
    cleaned = redact_research_text(raw.replace("\x00", "\\x00"), extra_roots=extra_roots).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 24:
        return cleaned[:max_chars]
    return f"{cleaned[: max_chars - 18].rstrip()}\n...[truncated]..."


def _redact_bounded_research_payload(
    value: Any,
    *,
    extra_roots: Sequence[Path | str] = (),
    max_str_chars: int = MAX_RESEARCH_SSE_STRING_CHARS,
    max_list_items: int = MAX_RESEARCH_SSE_LIST_ITEMS,
) -> Any:
    if isinstance(value, str):
        cleaned = redact_research_text(value, extra_roots=extra_roots)
        if len(cleaned) > max_str_chars:
            return f"{cleaned[: max(0, max_str_chars - 3)].rstrip()}..."
        return cleaned
    if isinstance(value, dict):
        return {
            str(k): _redact_bounded_research_payload(
                v,
                extra_roots=extra_roots,
                max_str_chars=max_str_chars,
                max_list_items=max_list_items,
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [
            _redact_bounded_research_payload(
                item,
                extra_roots=extra_roots,
                max_str_chars=max_str_chars,
                max_list_items=max_list_items,
            )
            for item in value[:max_list_items]
        ]
    return value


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


def redact_research_contract(
    contract: ResearchContract,
    *,
    extra_roots: Sequence[Path | str] = (),
) -> ResearchContract:
    """Return a copy of `contract` with secrets & host paths redacted across free-form fields."""

    def redact_key(value: str) -> str:
        # Bracketed redaction markers are invalid wire keys.
        return (
            value if redact_research_text(value, extra_roots=extra_roots) == value else "REDACTED"
        )

    task = contract.task
    if isinstance(task, DiscoveryTask):
        redacted_task: DiscoveryTask | OptimizationTask | FeasibilityTask = task.model_copy(
            update={
                "decision_blocked": redact_research_text(
                    task.decision_blocked, extra_roots=extra_roots
                )
            }
        )
    elif isinstance(task, FeasibilityTask):
        redacted_task = task.model_copy(
            update={
                "baseline_h0": redact_research_text(task.baseline_h0, extra_roots=extra_roots),
                "intervention_h1": redact_research_text(
                    task.intervention_h1, extra_roots=extra_roots
                ),
                "falsifier": redact_research_text(task.falsifier, extra_roots=extra_roots),
            }
        )
    else:
        redacted_task = task.model_copy(
            update={
                "metric_name": redact_key(task.metric_name),
                "unit": redact_research_text(task.unit, extra_roots=extra_roots),
            }
        )
    return contract.model_copy(
        update={
            "question": redact_research_text(contract.question, extra_roots=extra_roots),
            "backend": redact_key(contract.backend),
            "task": redacted_task,
        }
    )


def redact_research_decision_summary(
    summary: ResearchDecisionSummary,
    *,
    extra_roots: Sequence[Path | str] = (),
) -> ResearchDecisionSummary:
    """Return a copy of `summary` with secrets and host paths redacted."""
    return summary.model_copy(
        update={
            "backend": redact_research_text(summary.backend, extra_roots=extra_roots),
            "substate": redact_research_text(summary.substate, extra_roots=extra_roots),
            "suggested_preview_cli": redact_optional_research_text(
                summary.suggested_preview_cli, extra_roots=extra_roots
            ),
        }
    )


def redact_research_detail(
    detail: ResearchDetailResponse,
    *,
    extra_roots: Sequence[Path | str] = (),
) -> ResearchDetailResponse:
    """Return a copy of `detail` with secrets and raw host paths redacted throughout."""
    contract_summary = (
        detail.contract_summary.model_copy(
            update={
                "question": redact_research_text(
                    detail.contract_summary.question, extra_roots=extra_roots
                ),
                "backend": redact_research_text(
                    detail.contract_summary.backend, extra_roots=extra_roots
                ),
                "decision_blocked": redact_optional_research_text(
                    detail.contract_summary.decision_blocked, extra_roots=extra_roots
                ),
                "metric_name": redact_optional_research_text(
                    detail.contract_summary.metric_name, extra_roots=extra_roots
                ),
                "unit": redact_optional_research_text(
                    detail.contract_summary.unit, extra_roots=extra_roots
                ),
                "baseline_h0": redact_optional_research_text(
                    detail.contract_summary.baseline_h0, extra_roots=extra_roots
                ),
                "intervention_h1": redact_optional_research_text(
                    detail.contract_summary.intervention_h1, extra_roots=extra_roots
                ),
                "falsifier": redact_optional_research_text(
                    detail.contract_summary.falsifier, extra_roots=extra_roots
                ),
            }
        )
        if detail.contract_summary is not None
        else None
    )
    trials = [
        tr.model_copy(
            update={
                "trial_id": redact_research_text(tr.trial_id, extra_roots=extra_roots)[:128],
                "parent_trial_id": (
                    redact_research_text(tr.parent_trial_id, extra_roots=extra_roots)[:128]
                    if tr.parent_trial_id is not None
                    else None
                ),
            }
        )
        for tr in detail.trials
    ]
    replay = (
        detail.observed_replay_summary.model_copy(
            update={
                "metric_name": redact_optional_research_text(
                    detail.observed_replay_summary.metric_name, extra_roots=extra_roots
                ),
                "unit": redact_optional_research_text(
                    detail.observed_replay_summary.unit, extra_roots=extra_roots
                ),
                "critical_slice_regressions": [
                    redact_research_text(item, extra_roots=extra_roots)
                    for item in detail.observed_replay_summary.critical_slice_regressions
                ],
                "falsifiers_triggered": [
                    redact_research_text(item, extra_roots=extra_roots)
                    for item in detail.observed_replay_summary.falsifiers_triggered
                ],
            }
        )
        if detail.observed_replay_summary is not None
        else None
    )
    audit = (
        detail.audit_summary.model_copy(
            update={
                "rationale": redact_research_text(
                    detail.audit_summary.rationale, extra_roots=extra_roots
                ),
                "deterministic_vetoes": [
                    redact_research_text(item, extra_roots=extra_roots)
                    for item in detail.audit_summary.deterministic_vetoes
                ],
                "auditor_summary": redact_optional_research_text(
                    detail.audit_summary.auditor_summary, extra_roots=extra_roots
                ),
                "skeptic_summary": redact_optional_research_text(
                    detail.audit_summary.skeptic_summary, extra_roots=extra_roots
                ),
                "outcome_tag": redact_optional_research_text(
                    detail.audit_summary.outcome_tag, extra_roots=extra_roots
                ),
            }
        )
        if detail.audit_summary is not None
        else None
    )
    decisions = [
        dec.model_copy(
            update={
                "actor": redact_optional_research_text(dec.actor, extra_roots=extra_roots),
                "reason": redact_research_text(dec.reason, extra_roots=extra_roots),
            }
        )
        for dec in detail.decision_history
    ]
    return detail.model_copy(
        update={
            "title": redact_research_text(detail.title, extra_roots=extra_roots),
            "backend": redact_research_text(detail.backend, extra_roots=extra_roots),
            "contract_summary": contract_summary,
            "trials": trials,
            "observed_replay_summary": replay,
            "audit_summary": audit,
            "decision_history": decisions,
            "report_excerpt": bound_redacted_research_text(
                detail.report_excerpt,
                max_chars=MAX_RESEARCH_REPORT_EXCERPT_CHARS,
                extra_roots=extra_roots,
            ),
            "suggested_preview_cli": redact_optional_research_text(
                detail.suggested_preview_cli, extra_roots=extra_roots
            ),
            "suggested_decide_cli": redact_optional_research_text(
                detail.suggested_decide_cli, extra_roots=extra_roots
            ),
        }
    )


def redact_spec_view(
    view: SpecView,
    *,
    extra_roots: Sequence[Path | str] = (),
) -> SpecView:
    """Return a copy of `view` with secrets redacted from gate/handoff/research fields."""
    return view.model_copy(
        update={
            "gate_reason": redact_research_text(view.gate_reason, extra_roots=extra_roots)
            if (view.research is not None or view.research_summary is not None)
            else redact_text(view.gate_reason),
            "suggested_cli": redact_optional_text(view.suggested_cli),
            "executor_host": redact_optional_text(view.executor_host),
            "verify_cmd": redact_optional_text(view.verify_cmd),
            "fast_verify_cmd": redact_optional_text(view.fast_verify_cmd),
            "title": redact_research_text(view.title, extra_roots=extra_roots)
            if (view.research is not None or view.research_summary is not None)
            else redact_text(view.title),
            "body_markdown": redact_research_text(view.body_markdown, extra_roots=extra_roots)
            if (view.research is not None or view.research_summary is not None)
            else redact_text(view.body_markdown),
            "dispatch_error_excerpt": redact_optional_text(view.dispatch_error_excerpt),
            "pr_url": redact_optional_text(view.pr_url),
            "handoff": redact_handoff_envelope(view.handoff) if view.handoff is not None else None,
            "boundary_pause": (
                redact_boundary_pause_summary(view.boundary_pause)
                if view.boundary_pause is not None
                else None
            ),
            "research": (
                redact_research_contract(view.research, extra_roots=extra_roots)
                if view.research is not None
                else None
            ),
            "research_summary": (
                redact_research_decision_summary(view.research_summary, extra_roots=extra_roots)
                if view.research_summary is not None
                else None
            ),
            "hold_reason": redact_optional_text(view.hold_reason),
            "held_by": redact_optional_text(view.held_by),
            "forced_verify_profile": redact_optional_text(view.forced_verify_profile),
        }
    )


def _redacted_run_fields(
    run: RunRecord, research_roots: Sequence[Path | str] | None
) -> dict[str, Any]:
    grant = run.boundary_approval
    clean = (
        partial(redact_research_text, extra_roots=research_roots)
        if research_roots is not None
        else redact_text
    )
    return {
        "status_reason": clean(run.status_reason),
        "suggested_cli": clean(run.suggested_cli) if run.suggested_cli else run.suggested_cli,
        "executor_host": clean(run.executor_host) if run.executor_host else run.executor_host,
        "worktree_path": clean(run.worktree_path) if run.worktree_path else run.worktree_path,
        "pr_url": clean(run.pr_url) if run.pr_url else run.pr_url,
        "changed_files": [clean(path) for path in run.changed_files],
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


def redact_run_record(
    run: RunRecord, *, research_roots: Sequence[Path | str] | None = None
) -> RunRecord:
    """Redact secrets and, for research attempts, raw host paths."""
    return run.model_copy(update=_redacted_run_fields(run, research_roots))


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


def redact_run_detail(
    detail: RunDetail, *, research_roots: Sequence[Path | str] | None = None
) -> RunDetail:
    """Return a copy of `detail` with secrets redacted from steps, findings, and reasons."""
    clean = (
        partial(redact_research_text, extra_roots=research_roots)
        if research_roots is not None
        else redact_text
    )
    steps = [
        step.model_copy(
            update={
                "summary": clean(step.summary),
                "output_excerpt": clean(step.output_excerpt),
                "diff_excerpt": clean(step.diff_excerpt),
            }
        )
        for step in detail.steps
    ]
    findings = [redact_review_finding(finding) for finding in detail.findings]
    return detail.model_copy(
        update={
            **_redacted_run_fields(detail, research_roots),
            "steps": steps,
            "findings": findings,
        }
    )


def redact_runtime_event(
    event: RuntimeEvent,
    *,
    extra_roots: Sequence[Path | str] = (),
) -> RuntimeEvent:
    """Return a copy of `event` with secrets (and research host paths) redacted & bounded."""
    if (
        event.event_type.startswith("research.")
        or event.payload.get("gate") == NeedsHumanGate.RESEARCH_DECISION_REQUIRED.value
        or event.payload.get("attempt_id")
    ):
        redacted_msg = redact_research_text(event.message, extra_roots=extra_roots)
        if len(redacted_msg) > MAX_RESEARCH_SSE_STRING_CHARS:
            redacted_msg = f"{redacted_msg[: MAX_RESEARCH_SSE_STRING_CHARS - 3].rstrip()}..."
        return event.model_copy(
            update={
                "message": redacted_msg,
                "payload": _redact_bounded_research_payload(
                    event.payload,
                    extra_roots=extra_roots,
                ),
            }
        )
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
        extra_roots = (ctx.workspace_root, ctx.control_root, ctx.target_repo, ctx.state_dir)
        views = [redact_spec_view(view, extra_roots=extra_roots) for view in views]
    return views


# ----------------------------------------------------------------------
# Read-Only Research Projections (`SpecView.research_summary`, Detail, Portfolio)
# ----------------------------------------------------------------------


def _parse_research_verdict_json(raw: str | None) -> dict[str, Any]:
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def _safe_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        val = float(value)
        return val if val == val and abs(val) != float("inf") else None
    return None


def _safe_nonneg_int_value(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float) and value == value and abs(value) != float("inf"):
        return max(0, int(value))
    return 0


def _summarize_budget_ledger_rows(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[ResearchBudgetLedgerSummary, bool]:
    """Compute reserved vs settled budget accounting and detect budget discrepancies."""
    reserved = {dim: 0 for dim in (*_ADDITIVE_BUDGET_DIMS, "parallelism")}
    settled = {dim: 0 for dim in (*_ADDITIVE_BUDGET_DIMS, "parallelism")}
    peak_parallelism = 0
    by_alloc_kinds: dict[str, set[str]] = {}
    reserve_rows: dict[str, Mapping[str, Any]] = {}

    for row in rows:
        alloc_id = str(row["allocation_id"])
        kind = str(row["entry_kind"])
        by_alloc_kinds.setdefault(alloc_id, set()).add(kind)
        if kind == "reserve":
            reserve_rows[alloc_id] = row
            for dim in _ADDITIVE_BUDGET_DIMS:
                reserved[dim] += _safe_nonneg_int_value(row[dim])
            reserved["parallelism"] = max(
                reserved["parallelism"], _safe_nonneg_int_value(row["parallelism"])
            )
        elif kind == "settle":
            for dim in _ADDITIVE_BUDGET_DIMS:
                settled[dim] += _safe_nonneg_int_value(row[dim])
            settled["parallelism"] = max(
                settled["parallelism"], _safe_nonneg_int_value(row["parallelism"])
            )
            peak_parallelism = max(peak_parallelism, _safe_nonneg_int_value(row["parallelism"]))

    retained_count = 0
    unknown_count = 0
    for alloc_id, kinds in by_alloc_kinds.items():
        if "settle" not in kinds and "release" not in kinds:
            retained_count += 1
            if "unknown_hold" in kinds:
                unknown_count += 1
            if alloc_id in reserve_rows:
                peak_parallelism = max(
                    peak_parallelism, _safe_nonneg_int_value(reserve_rows[alloc_id]["parallelism"])
                )

    ratios: list[float] = []
    has_overshoot = False
    for dim in _ADDITIVE_BUDGET_DIMS:
        res_v = reserved[dim]
        set_v = settled[dim]
        if res_v > 0:
            ratios.append(set_v / res_v)
            if set_v > res_v:
                has_overshoot = True
    if reserved["parallelism"] > 0 and settled["parallelism"] > reserved["parallelism"]:
        has_overshoot = True

    utilization_ratio = round(max(ratios), 4) if ratios else None
    has_discrepancy = has_overshoot or unknown_count > 0

    summary = ResearchBudgetLedgerSummary(
        reserved=ResearchBudgetDimensionSummary(**reserved),
        settled=ResearchBudgetDimensionSummary(**settled),
        peak_parallelism=peak_parallelism,
        retained_allocations_count=retained_count,
        unknown_allocations_count=unknown_count,
        utilization_ratio=utilization_ratio,
        entries_count=len(rows),
    )
    return summary, has_discrepancy


def _extract_research_audit_fields(
    *,
    substate: str,
    bundle_sha: str | None,
    audit_sha: str | None,
    auditor_report_sha: str | None,
    skeptic_report_sha: str | None,
    verdict_meta: Mapping[str, Any],
    run: RunRecord | None,
) -> tuple[
    Literal["framed", "supported", "falsified", "inconclusive", "invalid"] | None,
    list[str],
    str | None,
    bool,
    list[str],
    bool,
]:
    raw_finding = verdict_meta.get("finding")
    finding: Literal["framed", "supported", "falsified", "inconclusive", "invalid"] | None = None
    if raw_finding == "framed":
        finding = "framed"
    elif raw_finding == "supported":
        finding = "supported"
    elif raw_finding == "falsified":
        finding = "falsified"
    elif raw_finding == "inconclusive":
        finding = "inconclusive"
    elif raw_finding == "invalid":
        finding = "invalid"
    reusable_patch = verdict_meta.get("reusable_patch") is True and finding == "supported"

    deterministic_vetoes: list[str] = []
    raw_errors = verdict_meta.get("integrity_errors")
    if isinstance(raw_errors, list):
        for err in raw_errors:
            text = str(err).strip()
            if text:
                deterministic_vetoes.append(text)
    raw_incomplete = verdict_meta.get("incomplete_reasons")
    if isinstance(raw_incomplete, list):
        for inc in raw_incomplete:
            text = str(inc).strip()
            if text and text not in deterministic_vetoes:
                deterministic_vetoes.append(text)
    promote_blocked = verdict_meta.get("promote_blocked_by_stage_two") is True
    if promote_blocked:
        stage_two_note = "stage_two external attestation required (PROMOTE blocked)"
        if stage_two_note not in deterministic_vetoes:
            deterministic_vetoes.append(stage_two_note)

    admissible_actions: list[str] = []
    outcome_tag: str | None = None
    is_awaiting_gate = (
        substate == "awaiting_decision"
        and bundle_sha is not None
        and audit_sha is not None
        and (
            run is None
            or (
                run.phase == RunPhase.NEEDS_HUMAN
                and run.needs_human_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED
            )
        )
    )
    is_infra_aborted = verdict_meta.get("outcome") == "infra_aborted" and (
        run is None
        or (
            run.phase == RunPhase.NEEDS_HUMAN
            and run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        )
    )

    if is_awaiting_gate:
        eff_finding = finding or "invalid"
        outcome_tag = f"audited:{eff_finding}"
        raw_adm = verdict_meta.get("admissible_actions")
        if isinstance(raw_adm, list) and raw_adm:
            admissible_actions = [str(a).strip().upper() for a in raw_adm if str(a).strip()]
        elif eff_finding == "invalid":
            admissible_actions = ["DROP", "DEFER"]
        elif eff_finding in {"falsified", "inconclusive"}:
            admissible_actions = ["REWRITE", "DROP", "DEFER"]
        else:
            admissible_actions = (
                ["REWRITE", "DROP", "DEFER"]
                if promote_blocked
                else ["PROMOTE", "REWRITE", "DROP", "DEFER"]
            )
    elif is_infra_aborted:
        outcome_tag = "infra_aborted"
        admissible_actions = ["DROP"]
    elif finding is not None:
        outcome_tag = f"audited:{finding}"
    elif isinstance(verdict_meta.get("outcome"), str):
        outcome_tag = str(verdict_meta["outcome"])

    skeptic_downgrade = verdict_meta.get("skeptic_downgrade")
    has_vetoes = bool(
        deterministic_vetoes
        or finding == "invalid"
        or verdict_meta.get("evidence_audit_complete") is False
        or verdict_meta.get("skeptic_agrees") is False
        or (isinstance(skeptic_downgrade, str) and skeptic_downgrade not in {"", "none"})
    )
    return (
        finding,
        admissible_actions,
        outcome_tag,
        reusable_patch,
        deterministic_vetoes,
        has_vetoes,
    )


def _build_research_cli_hints(
    spec_id: str,
    *,
    admissible_actions: Sequence[str],
    active_revision: int,
    cli_project_flag: str = "",
) -> tuple[str | None, str | None]:
    """Build shell-quoted read-only preview & decide CLI hints from admissible actions."""
    if not admissible_actions:
        return None, None
    quoted_spec = shlex.quote(spec_id)
    safe_proj = _sanitize_cli_project_flag(cli_project_flag)
    upper_actions = [a.strip().upper() for a in admissible_actions]

    if "PROMOTE" in upper_actions:
        action_flag = "--action promote --to feat"
    elif "REWRITE" in upper_actions:
        action_flag = "--action rewrite --to feat"
    elif "DROP" in upper_actions:
        action_flag = "--action drop"
    elif "DEFER" in upper_actions:
        action_flag = "--action defer"
    else:
        return None, None

    preview_cli = f"forgecruise research preview {quoted_spec} {action_flag}{safe_proj}"
    decide_cli = (
        f"forgecruise research decide {quoted_spec} {action_flag} "
        f"--revision {int(active_revision)} --decision-sha <DECISION_SHA>{safe_proj}"
    )
    return preview_cli, decide_cli


def _fetch_research_summaries_readonly(
    store: RuntimeStore,
    specs: Sequence[SpecContract],
    *,
    latest_runs_by_spec: Mapping[str, RunRecord],
    cli_project_flag: str = "",
) -> dict[str, ResearchDecisionSummary]:
    """Load research summaries in bounded batches (`mode=ro`)."""
    from forgecruise.store import BULK_QUERY_CHUNK_SIZE

    conn = getattr(store, "_conn", None)
    lock = getattr(store, "_lock", None)
    if conn is None or lock is None:
        return {}

    specs_by_key = {spec.id.strip().upper(): spec for spec in specs}
    with lock:
        try:
            att_rows = conn.execute(
                """
                SELECT *
                FROM research_attempts
                ORDER BY epoch DESC, created_at DESC, rowid DESC
                """
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return {}
            raise

        latest_by_spec: dict[str, sqlite3.Row] = {}
        for row in att_rows:
            spec_key = str(row["spec_id"]).strip().upper()
            if spec_key not in latest_by_spec:
                latest_by_spec[spec_key] = row

        if not latest_by_spec:
            return {}

        attempt_ids = [str(row["attempt_id"]) for row in latest_by_spec.values()]
        trial_counts: dict[str, tuple[int, int]] = {}
        budget_by_attempt: dict[str, list[dict[str, Any]]] = {}
        for chunk in batched(attempt_ids, BULK_QUERY_CHUNK_SIZE):
            placeholders = ",".join("?" for _ in chunk)

            try:
                trial_rows = conn.execute(
                    f"""
                    SELECT
                        attempt_id,
                        COUNT(*) AS total_count,
                        SUM(CASE WHEN state = 'completed' THEN 1 ELSE 0 END) AS kept_count
                    FROM research_trials
                    WHERE attempt_id IN ({placeholders})
                    GROUP BY attempt_id
                    """,
                    chunk,
                ).fetchall()
                for trow in trial_rows:
                    trial_counts[str(trow["attempt_id"])] = (
                        int(trow["total_count"] or 0),
                        int(trow["kept_count"] or 0),
                    )
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc).lower():
                    raise

            try:
                budget_rows = conn.execute(
                    f"""
                    SELECT *
                    FROM research_budget_ledger
                    WHERE attempt_id IN ({placeholders})
                    """,
                    chunk,
                ).fetchall()
                for brow in budget_rows:
                    budget_by_attempt.setdefault(str(brow["attempt_id"]), []).append(dict(brow))
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc).lower():
                    raise

    summaries: dict[str, ResearchDecisionSummary] = {}
    for spec_key, row in latest_by_spec.items():
        att_id = str(row["attempt_id"])
        run_id = str(row["run_id"])
        spec = specs_by_key.get(spec_key)
        run = latest_runs_by_spec.get(spec_key)
        run_for_attempt = run if (run is not None and run.id == run_id) else None
        verdict_meta = _parse_research_verdict_json(row["verdict_json"])

        mode: Literal["A", "B", "C"] | None = None
        if (
            spec is not None
            and spec.research is not None
            and compute_spec_sha(spec) == row["spec_sha"]
        ):
            mode = spec.research.task.mode

        trials_count, kept_count = trial_counts.get(att_id, (0, 0))
        budget_summary, _disc = _summarize_budget_ledger_rows(budget_by_attempt.get(att_id, ()))
        (
            finding,
            admissible_actions,
            _outcome_tag,
            reusable_patch,
            _vetoes,
            has_vetoes,
        ) = _extract_research_audit_fields(
            substate=str(row["substate"]),
            bundle_sha=row["bundle_sha"],
            audit_sha=row["audit_sha"],
            auditor_report_sha=row["auditor_report_sha"],
            skeptic_report_sha=row["skeptic_report_sha"],
            verdict_meta=verdict_meta,
            run=run_for_attempt,
        )
        preview_cli, _decide_cli = _build_research_cli_hints(
            spec.id if spec is not None else str(row["spec_id"]),
            admissible_actions=admissible_actions,
            active_revision=int(row["active_revision"] or 0),
            cli_project_flag=cli_project_flag,
        )
        summaries[spec_key] = ResearchDecisionSummary(
            attempt_id=att_id,
            run_id=run_id,
            mode=mode,
            backend=str(row["backend"]),
            substate=str(row["substate"]),
            trials_count=trials_count,
            kept_count=kept_count,
            finding=finding,
            reusable_patch=reusable_patch,
            active_revision=int(row["active_revision"] or 0),
            budget_utilization_ratio=budget_summary.utilization_ratio,
            has_vetoes=has_vetoes,
            admissible_actions=admissible_actions,
            suggested_preview_cli=preview_cli,
        )
    return summaries


def _read_regular_file_safe_bounded(
    target: Path,
    *,
    allowed_root: Path,
    max_bytes: int = 256 * 1024,
) -> str | None:
    """Safely read a regular file within `allowed_root` without following symlinks."""
    if not target.is_absolute():
        return None
    try:
        # Keep the lexical path so _parent rejects '..' and opens each directory no-follow.
        relative = target.relative_to(allowed_root)
        with _parent(allowed_root, relative, create=False) as parent:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(relative.name, flags, dir_fd=parent)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
                    return None
                data = os.read(fd, info.st_size + 1)
                if len(data) != info.st_size:
                    return None
                return data.decode("utf-8", errors="replace")
            finally:
                os.close(fd)
    except (OSError, ValueError):
        return None


def _extract_sealed_report_sha(sealed_meta: Any) -> str | None:
    """Extract validated report SHA-256 from `sealed_bundle.json` or `seal_manifest.json`."""
    if not isinstance(sealed_meta, dict):
        return None
    raw_report_sha = sealed_meta.get("report_sha")
    if isinstance(raw_report_sha, str):
        candidate = raw_report_sha.strip().lower()
        if DIGEST_RE.fullmatch(candidate):
            return candidate
    files_val = sealed_meta.get("files")
    if isinstance(files_val, list):
        for entry in files_val:
            if not isinstance(entry, dict):
                continue
            role = str(entry.get("role") or "").strip().lower()
            rel_path = str(entry.get("path") or "").strip()
            if role == "report" or rel_path == "report.md":
                raw_sha = entry.get("sha256")
                if isinstance(raw_sha, str):
                    candidate = raw_sha.strip().lower()
                    if DIGEST_RE.fullmatch(candidate):
                        return candidate
    elif isinstance(files_val, dict):
        report_entry = files_val.get("report.md")
        if isinstance(report_entry, dict) and isinstance(report_entry.get("sha256"), str):
            candidate = str(report_entry["sha256"]).strip().lower()
            if DIGEST_RE.fullmatch(candidate):
                return candidate
    return None


def _resolve_research_report_excerpt(
    *,
    ctx: WorkspaceContext,
    store: RuntimeStore,
    attempt_id: str,
    verdict_meta: Mapping[str, Any],
    decisions: Sequence[Mapping[str, Any]],
    extra_roots: Sequence[Path | str],
) -> str:
    """Resolve bounded, redacted Markdown report excerpt without leaking host paths or secrets."""
    for key in ("report_excerpt", "bounded_report_excerpt"):
        raw_val = verdict_meta.get(key)
        if isinstance(raw_val, str) and raw_val.strip():
            return bound_redacted_research_text(
                raw_val,
                max_chars=MAX_RESEARCH_REPORT_EXCERPT_CHARS,
                extra_roots=extra_roots,
            )

    # Check controller-sealed bundle blobs under state_dir (read-only, symlink-safe).
    clean_attempt = attempt_id.strip()
    if clean_attempt and "/" not in clean_attempt and ".." not in clean_attempt:
        safe_stem = re.sub(r"[^A-Za-z0-9._-]", "_", clean_attempt)
        candidate_sealed_dirs = (
            ctx.state_dir / "research" / "adapters" / "sealed" / safe_stem,
            ctx.state_dir / "research" / "sealed" / safe_stem,
            ctx.state_dir / "research" / "exchanges" / safe_stem / "sealed",
        )
        for sealed_dir in candidate_sealed_dirs:
            report_sha: str | None = None
            for meta_name in ("sealed_bundle.json", "seal_manifest.json"):
                sealed_meta_text = _read_regular_file_safe_bounded(
                    sealed_dir / meta_name,
                    allowed_root=ctx.state_dir,
                    max_bytes=128 * 1024,
                )
                if not sealed_meta_text:
                    continue
                try:
                    sealed_meta = json.loads(sealed_meta_text)
                except ValueError:
                    sealed_meta = None
                report_sha = _extract_sealed_report_sha(sealed_meta)
                if report_sha:
                    break
            if report_sha:
                blob_text = _read_regular_file_safe_bounded(
                    sealed_dir / "blobs" / report_sha,
                    allowed_root=ctx.state_dir,
                    max_bytes=256 * 1024,
                )
                if blob_text and blob_text.strip():
                    return bound_redacted_research_text(
                        blob_text,
                        max_chars=MAX_RESEARCH_REPORT_EXCERPT_CHARS,
                        extra_roots=extra_roots,
                    )

    # Check applied experiment report materialized by outbox (if readable inside control/repo root).
    for dec in reversed(decisions):
        dec_sha = str(dec.get("decision_sha") or "")
        if not dec_sha:
            continue
        outbox_rows = store.list_research_outbox(decision_sha=dec_sha)
        for ob in outbox_rows:
            if ob.get("effect_kind") == "experiment_report" and ob.get("status") == "applied":
                raw_target = ob.get("canonical_target")
                if isinstance(raw_target, str) and raw_target.strip():
                    candidate_path = Path(raw_target)
                    for root in (ctx.control_root, ctx.target_repo, ctx.workspace_root):
                        report_text = _read_regular_file_safe_bounded(
                            candidate_path,
                            allowed_root=root,
                            max_bytes=256 * 1024,
                        )
                        if report_text and report_text.strip():
                            return bound_redacted_research_text(
                                report_text,
                                max_chars=MAX_RESEARCH_REPORT_EXCERPT_CHARS,
                                extra_roots=extra_roots,
                            )

    # Synthesize concise Markdown summary from durable verdict/auditor/skeptic notes.
    sections: list[str] = []
    rationale = str(verdict_meta.get("rationale") or verdict_meta.get("reason") or "").strip()
    if rationale:
        sections.append(f"### Audit Rationale\n\n{rationale}")
    auditor_summary = str(verdict_meta.get("auditor_summary") or "").strip()
    if auditor_summary:
        sections.append(f"### 0-Lessons Evidence Auditor\n\n{auditor_summary}")
    skeptic_summary = str(verdict_meta.get("skeptic_summary") or "").strip()
    if skeptic_summary:
        sections.append(f"### 0-Lessons Evidence Skeptic\n\n{skeptic_summary}")
    if not sections:
        return ""
    return bound_redacted_research_text(
        "\n\n".join(sections),
        max_chars=MAX_RESEARCH_REPORT_EXCERPT_CHARS,
        extra_roots=extra_roots,
    )


def query_spec_research_detail(
    ctx: WorkspaceContext,
    spec_id: str,
    *,
    store: RuntimeStore | None = None,
    run_id: str | None = None,
    attempt_id: str | None = None,
    redact: bool = True,
) -> ResearchDetailResponse | None:
    """Strictly read-only attempt-scoped research detail query (degrades cleanly on pre-v9 DBs)."""
    from forgecruise.specs import FilesystemSpecStore, SpecNotFoundError

    if store is None:
        return None

    norm_spec_id = spec_id.strip().upper()
    clean_run_id = run_id.strip() if run_id and run_id.strip() else None
    clean_attempt_id = attempt_id.strip() if attempt_id and attempt_id.strip() else None

    attempts = store.list_research_attempts(spec_id=norm_spec_id)
    if not attempts:
        return None

    available_attempts = [att.attempt_id for att in attempts]
    selected = None
    if clean_attempt_id is not None:
        for att in attempts:
            if att.attempt_id == clean_attempt_id:
                if clean_run_id is not None and att.run_id != clean_run_id:
                    return None
                selected = att
                break
    elif clean_run_id is not None:
        for att in attempts:
            if att.run_id == clean_run_id:
                selected = att
                break
    else:
        selected = attempts[0]

    if selected is None:
        return None

    spec: SpecContract | None = None
    try:
        spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
        spec = spec_store.get_spec(norm_spec_id)
        if compute_spec_sha(spec) != selected.spec_sha:
            # Never describe an earlier attempt with a newer contract or optimization goal.
            spec = None
    except (SpecNotFoundError, OSError, ValueError):
        spec = None

    run = store.get_run(selected.run_id)
    raw_trials = store.list_research_trials(selected.attempt_id)
    raw_budget = store.list_research_budget_entries(selected.attempt_id)
    raw_decisions = store.list_research_decisions(attempt_id=selected.attempt_id)
    verdict_meta = _parse_research_verdict_json(selected.verdict_json)

    contract_summary: ResearchContractSummary | None = None
    if spec is not None and spec.research is not None:
        c = spec.research
        task = c.task
        if isinstance(task, DiscoveryTask):
            contract_summary = ResearchContractSummary(
                question=c.question,
                backend=c.backend,
                mode="A",
                stage_two=c.stage_two,
                decision_blocked=task.decision_blocked,
            )
        elif isinstance(task, OptimizationTask):
            contract_summary = ResearchContractSummary(
                question=c.question,
                backend=c.backend,
                mode="B",
                stage_two=c.stage_two,
                metric_name=task.metric_name,
                unit=task.unit,
                direction=task.direction,
                min_effect=task.min_effect,
            )
        elif isinstance(task, FeasibilityTask):
            contract_summary = ResearchContractSummary(
                question=c.question,
                backend=c.backend,
                mode="C",
                stage_two=c.stage_two,
                baseline_h0=task.baseline_h0,
                intervention_h1=task.intervention_h1,
                falsifier=task.falsifier,
            )

    trials_total = len(raw_trials)
    kept_count = sum(1 for tr in raw_trials if str(tr.get("state") or "") == "completed")
    trials_truncated = trials_total > MAX_RESEARCH_DETAIL_TRIALS
    bounded_trials = [
        ResearchTrialSummary(
            trial_id=str(tr["trial_id"]),
            parent_trial_id=(
                str(tr["parent_trial_id"]) if tr.get("parent_trial_id") is not None else None
            ),
            seq=_safe_nonneg_int_value(tr.get("seq")),
            state=str(tr.get("state") or "unknown"),
            claimed_score=_safe_float(tr.get("claimed_score")),
            seed=int(tr["seed"]) if isinstance(tr.get("seed"), int) else None,
            candidate_sha=(
                str(tr["candidate_sha"]) if tr.get("candidate_sha") is not None else None
            ),
            recorded_at=(str(tr["recorded_at"]) if tr.get("recorded_at") is not None else None),
        )
        for tr in raw_trials[:MAX_RESEARCH_DETAIL_TRIALS]
    ]

    completed_scores = [
        score
        for tr in raw_trials
        if str(tr.get("state") or "") == "completed"
        and (score := _safe_float(tr.get("claimed_score"))) is not None
    ]
    best_claimed_score: float | None = None
    if completed_scores:
        direction_hint = None
        if isinstance(verdict_meta.get("metric_summary"), Mapping):
            direction_hint = str(verdict_meta["metric_summary"].get("direction") or "").lower()
        if not direction_hint and contract_summary is not None:
            direction_hint = contract_summary.direction
        if direction_hint == "minimize":
            best_claimed_score = min(completed_scores)
        elif direction_hint == "maximize":
            best_claimed_score = max(completed_scores)

    observed_replay_summary: ResearchReplaySummary | None = None
    raw_ms = verdict_meta.get("metric_summary")
    if isinstance(raw_ms, Mapping):
        observed_replay_summary = ResearchReplaySummary(
            metric_name=(
                str(raw_ms["metric_name"]) if raw_ms.get("metric_name") is not None else None
            ),
            unit=str(raw_ms["unit"]) if raw_ms.get("unit") is not None else None,
            direction=str(raw_ms["direction"]) if raw_ms.get("direction") is not None else None,
            baseline_mean=_safe_float(raw_ms.get("baseline_mean")),
            candidate_mean=_safe_float(raw_ms.get("candidate_mean")),
            effect=_safe_float(raw_ms.get("effect")),
            ci_low=_safe_float(raw_ms.get("ci_low")),
            ci_high=_safe_float(raw_ms.get("ci_high")),
            baseline_invocations=_safe_nonneg_int_value(raw_ms.get("baseline_invocations")),
            candidate_invocations=_safe_nonneg_int_value(raw_ms.get("candidate_invocations")),
            best_claimed_score=best_claimed_score,
            critical_slice_regressions=[
                str(item)
                for item in (raw_ms.get("critical_slice_regressions") or [])
                if str(item).strip()
            ],
            falsifiers_triggered=[
                str(item)
                for item in (raw_ms.get("falsifiers_triggered") or [])
                if str(item).strip()
            ],
        )
    elif best_claimed_score is not None:
        observed_replay_summary = ResearchReplaySummary(best_claimed_score=best_claimed_score)

    (
        finding,
        admissible_actions,
        outcome_tag,
        reusable_patch,
        deterministic_vetoes,
        _has_vetoes,
    ) = _extract_research_audit_fields(
        substate=selected.substate,
        bundle_sha=selected.bundle_sha,
        audit_sha=selected.audit_sha,
        auditor_report_sha=selected.auditor_report_sha,
        skeptic_report_sha=selected.skeptic_report_sha,
        verdict_meta=verdict_meta,
        run=run,
    )

    audit_summary: ResearchAuditSummary | None = None
    if (
        finding is not None
        or selected.audit_sha is not None
        or selected.bundle_sha is not None
        or verdict_meta
    ):
        audit_summary = ResearchAuditSummary(
            finding=finding,
            rationale=str(verdict_meta.get("rationale") or verdict_meta.get("reason") or ""),
            reusable_patch=reusable_patch,
            bundle_sha=selected.bundle_sha,
            audit_sha=selected.audit_sha,
            auditor_report_sha=selected.auditor_report_sha,
            skeptic_report_sha=selected.skeptic_report_sha,
            evidence_audit_complete=(
                bool(verdict_meta["evidence_audit_complete"])
                if isinstance(verdict_meta.get("evidence_audit_complete"), bool)
                else None
            ),
            promote_blocked_by_stage_two=bool(verdict_meta.get("promote_blocked_by_stage_two")),
            deterministic_vetoes=deterministic_vetoes,
            auditor_summary=(
                str(verdict_meta["auditor_summary"])
                if verdict_meta.get("auditor_summary") is not None
                else None
            ),
            auditor_verdict=(
                str(verdict_meta["auditor_verdict"])
                if verdict_meta.get("auditor_verdict") is not None
                else None
            ),
            auditor_findings_count=_safe_nonneg_int_value(
                verdict_meta.get("auditor_findings_count")
            ),
            skeptic_summary=(
                str(verdict_meta["skeptic_summary"])
                if verdict_meta.get("skeptic_summary") is not None
                else None
            ),
            skeptic_agrees=(
                bool(verdict_meta["skeptic_agrees"])
                if isinstance(verdict_meta.get("skeptic_agrees"), bool)
                else None
            ),
            skeptic_downgrade=(
                str(verdict_meta["skeptic_downgrade"])
                if verdict_meta.get("skeptic_downgrade") is not None
                else None
            ),
            skeptic_challenges_count=_safe_nonneg_int_value(
                verdict_meta.get("skeptic_challenges_count")
            ),
            outcome_tag=outcome_tag,
            admissible_actions=admissible_actions,
        )

    budget_ledger_summary, _disc = _summarize_budget_ledger_rows(raw_budget)
    decision_history = [
        ResearchDecisionRecord(
            revision=max(1, _safe_nonneg_int_value(dec.get("revision"))),
            decision_sha=str(dec["decision_sha"]),
            action=str(dec["action"]),
            target_kind=(str(dec["target_kind"]) if dec.get("target_kind") is not None else None),
            actor=str(dec["actor"]) if dec.get("actor") is not None else None,
            reason=str(dec.get("reason") or ""),
            status=str(dec["status"]),
            created_at=str(dec["created_at"]),
            applied_at=str(dec["applied_at"]) if dec.get("applied_at") is not None else None,
        )
        for dec in raw_decisions
    ]

    extra_roots = (ctx.workspace_root, ctx.control_root, ctx.target_repo, ctx.state_dir)
    report_excerpt = _resolve_research_report_excerpt(
        ctx=ctx,
        store=store,
        attempt_id=selected.attempt_id,
        verdict_meta=verdict_meta,
        decisions=raw_decisions,
        extra_roots=extra_roots,
    )
    suggested_preview_cli, suggested_decide_cli = _build_research_cli_hints(
        norm_spec_id,
        admissible_actions=admissible_actions,
        active_revision=selected.active_revision,
        cli_project_flag=ctx.cli_project_flag,
    )

    detail = ResearchDetailResponse(
        project_id=ctx.project_id,
        spec_id=norm_spec_id,
        title=spec.title if spec is not None else norm_spec_id,
        run_id=selected.run_id,
        attempt_id=selected.attempt_id,
        epoch=selected.epoch,
        backend=selected.backend,
        substate=selected.substate,
        run_phase=run.phase if run is not None else None,
        needs_human_gate=run.needs_human_gate if run is not None else None,
        active_revision=selected.active_revision,
        base_oid=selected.base_oid,
        policy_sha=selected.policy_sha,
        request_sha=selected.request_sha,
        deadline_at=selected.deadline_at,
        created_at=selected.created_at,
        updated_at=selected.updated_at,
        contract_summary=contract_summary,
        trials=bounded_trials,
        trials_total=trials_total,
        trials_truncated=trials_truncated,
        kept_count=kept_count,
        observed_replay_summary=observed_replay_summary,
        audit_summary=audit_summary,
        budget_ledger_summary=budget_ledger_summary,
        decision_history=decision_history,
        report_excerpt=report_excerpt,
        suggested_preview_cli=suggested_preview_cli,
        suggested_decide_cli=suggested_decide_cli,
        available_attempts=available_attempts,
    )
    return redact_research_detail(detail, extra_roots=extra_roots) if redact else detail


def _load_research_membership_and_portfolio(
    store: RuntimeStore | None,
    *,
    lessons: Sequence[Lesson],
    effective_project_id: str | None,
    allowed_spec_ids: set[str] | None = None,
) -> tuple[set[tuple[str, str]], ResearchPortfolioSummary]:
    """Load durable `(project_id, run_id)` research keys & honest `ResearchPortfolioSummary`."""
    research_lessons = [les for les in lessons if les.provenance_spec_id is not None]
    if allowed_spec_ids is not None:
        research_lessons = [
            les
            for les in research_lessons
            if les.provenance_spec_id and les.provenance_spec_id.strip().upper() in allowed_spec_ids
        ]
    active_research_lessons_count = sum(
        1 for les in research_lessons if les.status == LessonStatus.ACTIVE
    )
    research_lesson_reversal_count = sum(
        1
        for les in research_lessons
        if les.status in {LessonStatus.DEPRECATED, LessonStatus.ARCHIVED}
        or les.superseded_by is not None
    )

    if store is None:
        return set(), ResearchPortfolioSummary(
            active_research_lessons_count=active_research_lessons_count,
            research_lesson_reversal_count=research_lesson_reversal_count,
        )

    attempts = store.list_research_attempts()
    research_run_keys: set[tuple[str, str]] = set()
    eff_proj = (effective_project_id or "").strip()
    for att in attempts:
        research_run_keys.add((eff_proj, att.run_id))
        research_run_keys.add(((att.project_id or "").strip(), att.run_id))
        if not eff_proj:
            research_run_keys.add(("", att.run_id))

    scoped_attempts = (
        [att for att in attempts if att.spec_id.strip().upper() in allowed_spec_ids]
        if allowed_spec_ids is not None
        else attempts
    )
    if not scoped_attempts:
        return research_run_keys, ResearchPortfolioSummary(
            active_research_lessons_count=active_research_lessons_count,
            research_lesson_reversal_count=research_lesson_reversal_count,
        )

    audited_decisions_count = 0
    claimed_wins_count = 0
    independently_confirmed_count = 0
    invalid_veto_count = 0
    falsified_count = 0
    inconclusive_count = 0
    budget_discrepancy_count = 0

    for att in scoped_attempts:
        verdict_meta = _parse_research_verdict_json(att.verdict_json)
        raw_finding = verdict_meta.get("finding")
        finding = (
            raw_finding
            if isinstance(raw_finding, str) and raw_finding in _VALID_RESEARCH_FINDINGS
            else None
        )
        trials = store.list_research_trials(att.attempt_id)
        decisions = store.list_research_decisions(attempt_id=att.attempt_id)
        budget_rows = store.list_research_budget_entries(att.attempt_id)
        _budget_summary, has_budget_disc = _summarize_budget_ledger_rows(budget_rows)

        if att.audit_sha is not None and decisions:
            audited_decisions_count += len(decisions)

        has_claimed_win = bool(
            verdict_meta.get("claimed_win") is True
            or verdict_meta.get("finalist_patch_sha")
            or any(
                str(tr.get("state") or "") == "completed"
                and _safe_float(tr.get("claimed_score")) is not None
                for tr in trials
            )
            or (
                isinstance(verdict_meta.get("metric_summary"), Mapping)
                and _safe_nonneg_int_value(
                    verdict_meta["metric_summary"].get("candidate_invocations")
                )
                > 0
            )
        )
        if has_claimed_win:
            claimed_wins_count += 1

        if att.audit_sha is not None and finding in {"supported", "framed"}:
            independently_confirmed_count += 1
        elif finding == "invalid":
            invalid_veto_count += 1
        elif finding == "falsified":
            falsified_count += 1
        elif finding == "inconclusive":
            inconclusive_count += 1

        if has_budget_disc or verdict_meta.get("budget_discrepancy") is True:
            budget_discrepancy_count += 1

    portfolio = ResearchPortfolioSummary(
        total_attempts=len(scoped_attempts),
        audited_decisions_count=audited_decisions_count,
        claimed_wins_count=claimed_wins_count,
        independently_confirmed_count=independently_confirmed_count,
        invalid_veto_count=invalid_veto_count,
        falsified_count=falsified_count,
        inconclusive_count=inconclusive_count,
        budget_discrepancy_count=budget_discrepancy_count,
        active_research_lessons_count=active_research_lessons_count,
        research_lesson_reversal_count=research_lesson_reversal_count,
    )
    return research_run_keys, portfolio


def merge_research_portfolios(
    portfolios: Sequence[ResearchPortfolioSummary | None],
) -> ResearchPortfolioSummary:
    """Deterministically sum per-project `ResearchPortfolioSummary` records."""
    valid = [p for p in portfolios if p is not None]
    if not valid:
        return ResearchPortfolioSummary()
    return ResearchPortfolioSummary(
        total_attempts=sum(p.total_attempts for p in valid),
        audited_decisions_count=sum(p.audited_decisions_count for p in valid),
        claimed_wins_count=sum(p.claimed_wins_count for p in valid),
        independently_confirmed_count=sum(p.independently_confirmed_count for p in valid),
        invalid_veto_count=sum(p.invalid_veto_count for p in valid),
        falsified_count=sum(p.falsified_count for p in valid),
        inconclusive_count=sum(p.inconclusive_count for p in valid),
        budget_discrepancy_count=sum(p.budget_discrepancy_count for p in valid),
        active_research_lessons_count=sum(p.active_research_lessons_count for p in valid),
        research_lesson_reversal_count=sum(p.research_lesson_reversal_count for p in valid),
    )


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
    research_run_keys: set[tuple[str, str]] = field(default_factory=set)
    research_portfolio: ResearchPortfolioSummary | None = None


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
    """Fetch scoped delivery runs, findings/steps/events, and research portfolio (`mode=ro`)."""
    from forgecruise.harness.lessons import FilesystemLessonStore
    from forgecruise.harness.telemetry import filter_delivery_runs
    from forgecruise.store import BULK_QUERY_CHUNK_SIZE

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
    allowed_owner_spec_ids: set[str] | None = (
        {
            spec.id.strip().upper()
            for spec in all_specs
            if matches_owner_filter(spec.owner, clean_owner)
        }
        if clean_owner is not None
        else None
    )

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

    runs: list[RunRecord] = []
    findings: list[ReviewFinding] = []
    steps: list[TimelineStep] = []
    failed_steps: list[TimelineStep] = []
    events: list[RuntimeEvent] = []
    research_run_keys: set[tuple[str, str]] = set()
    research_portfolio: ResearchPortfolioSummary | None = None
    eff_runtime_status = (
        runtime_status if runtime_status is not None else ("ok" if store is not None else "missing")
    )

    if store is not None:
        try:
            conn = getattr(store, "_conn", None)
            lock = getattr(store, "_lock", None)
            row_to_run = getattr(store, "_row_to_run", None)
            has_any_research_rows: bool | None = None
            raw_runs: list[RunRecord]

            if conn is not None and lock is not None and callable(row_to_run):
                if clean_owner is not None:
                    matching_ids = sorted(
                        {
                            spec.id
                            for spec in all_specs
                            if matches_owner_filter(spec.owner, clean_owner)
                        }
                    )
                else:
                    matching_ids = None

                if matching_ids is not None and len(matching_ids) > BULK_QUERY_CHUNK_SIZE:
                    # Store merges chunks in global rowid order.
                    raw_runs = store.list_runs(spec_ids=matching_ids)
                elif matching_ids is not None and not matching_ids:
                    raw_runs = []
                else:
                    where_sql = ""
                    params: list[Any] = []
                    if matching_ids is not None:
                        placeholders = ",".join("?" for _ in matching_ids)
                        where_sql = f"WHERE spec_id IN ({placeholders})"
                        params.extend(matching_ids)
                    with lock:
                        try:
                            run_rows = conn.execute(
                                (
                                    "SELECT rowid AS _fc_rowid, *, "
                                    "EXISTS(SELECT 1 FROM research_attempts LIMIT 1) "
                                    "AS _fc_has_any_research "
                                    f"FROM runs {where_sql} ORDER BY rowid DESC"
                                ),
                                params,
                            ).fetchall()
                            if run_rows:
                                has_any_research_rows = bool(run_rows[0]["_fc_has_any_research"])
                            raw_runs = [row_to_run(row) for row in run_rows]
                        except sqlite3.OperationalError as exc:
                            if "no such table" not in str(exc).lower():
                                raise
                            has_any_research_rows = False
                            raw_runs = (
                                store.list_runs(spec_ids=matching_ids)
                                if matching_ids is not None
                                else store.list_runs()
                            )
            else:
                if clean_owner is not None:
                    matching_ids = sorted(
                        {
                            spec.id
                            for spec in all_specs
                            if matches_owner_filter(spec.owner, clean_owner)
                        }
                    )
                    raw_runs = store.list_runs(spec_ids=matching_ids) if matching_ids else []
                else:
                    raw_runs = store.list_runs()

            if has_any_research_rows is False:
                research_run_keys, research_portfolio = _load_research_membership_and_portfolio(
                    None,
                    lessons=lessons,
                    effective_project_id=effective_project_id,
                    allowed_spec_ids=allowed_owner_spec_ids,
                )
            else:
                research_run_keys, research_portfolio = _load_research_membership_and_portfolio(
                    store,
                    lessons=lessons,
                    effective_project_id=effective_project_id,
                    allowed_spec_ids=allowed_owner_spec_ids,
                )

            tagged_runs = [
                (
                    run.model_copy(update={"project_id": effective_project_id})
                    if effective_project_id is not None
                    else run
                )
                for run in raw_runs
            ]
            # Exclude all research runs across every phase BEFORE joining findings/steps/events.
            runs = filter_delivery_runs(
                tagged_runs,
                research_run_keys=research_run_keys,
                default_project_id=effective_project_id,
            )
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
            research_run_keys = set()
            research_portfolio = None
            eff_runtime_status = "error"
    else:
        _, research_portfolio = _load_research_membership_and_portfolio(
            None,
            lessons=lessons,
            effective_project_id=effective_project_id,
            allowed_spec_ids=allowed_owner_spec_ids,
        )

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
        research_run_keys=research_run_keys,
        research_portfolio=research_portfolio,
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
        research_run_keys=data.research_run_keys,
        research_portfolio=data.research_portfolio,
    )
    hydrated_clusters = hydrate_cluster_evidence_excerpts(store, snapshot.clusters)
    snapshot = snapshot.model_copy(update={"clusters": hydrated_clusters})
    return redact_harness_snapshot(snapshot) if redact else snapshot
