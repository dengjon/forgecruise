"""Read-only SpecView projection joining Specs, SQLite runs, and remote `fc/state` envelopes."""

from __future__ import annotations

import shlex
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from forgecruise.models import (
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    NeedsHumanGate,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecStatus,
    SpecView,
)

if TYPE_CHECKING:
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


def project_spec_views(
    specs: list[SpecContract],
    *,
    latest_runs_by_spec: dict[str, RunRecord],
    run_counts_by_spec: dict[str, int],
    spec_updated_by_id: dict[str, str],
    cli_project_flag: str = "",
    default_branch: str | None = None,
    handoff_envelopes: dict[str, HandoffEnvelope] | None = None,
    include_body: bool = True,
) -> list[SpecView]:
    """Pure projection joining `specs`, local runs, and remote `fc/state` handoff envelopes."""
    if not specs:
        return []

    safe_project_flag = _sanitize_cli_project_flag(cli_project_flag)
    envelope_map: dict[str, HandoffEnvelope] = {}
    if handoff_envelopes:
        for key, env in handoff_envelopes.items():
            envelope_map[key.strip().upper()] = env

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
                    suggested_cli = f"forgecruise pr approve {quoted_spec}{safe_project_flag}"
                elif active_gate == NeedsHumanGate.SPEC_REVIEW_REQUIRED:
                    suggested_cli = f"forgecruise spec approve {quoted_spec}{safe_project_flag}"
                else:
                    suggested_cli = f"forgecruise run retry {quoted_spec}{safe_project_flag}"
            elif latest_run is not None:
                active_gate = latest_run.needs_human_gate
                gate_reason = latest_run.status_reason
                suggested_cli = latest_run.suggested_cli
                if suggested_cli is None:
                    if active_gate == NeedsHumanGate.AWAITING_PR_APPROVAL:
                        suggested_cli = f"forgecruise pr approve {quoted_spec}{safe_project_flag}"
                    elif active_gate == NeedsHumanGate.SPEC_REVIEW_REQUIRED:
                        suggested_cli = f"forgecruise spec approve {quoted_spec}{safe_project_flag}"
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
                is_live=is_live,
                needs_you=needs_you,
                project_default_branch=default_branch,
            )
        )
    return views


def build_spec_views(
    store: RuntimeStore,
    specs: list[SpecContract],
    *,
    cli_project_flag: str = "",
    default_branch: str | None = None,
    handoff_envelopes: dict[str, HandoffEnvelope] | None = None,
    include_body: bool = True,
) -> list[SpecView]:
    """Load run & spec metadata from `store` and project enriched read-only `SpecView` records."""
    if not specs:
        return []
    latest_runs_by_spec, run_counts_by_spec, spec_updated_by_id = (
        store.fetch_spec_projection_inputs()
    )
    return project_spec_views(
        specs,
        latest_runs_by_spec=latest_runs_by_spec,
        run_counts_by_spec=run_counts_by_spec,
        spec_updated_by_id=spec_updated_by_id,
        cli_project_flag=cli_project_flag,
        default_branch=default_branch,
        handoff_envelopes=handoff_envelopes,
        include_body=include_body,
    )
