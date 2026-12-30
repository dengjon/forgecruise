"""Crash-idempotent research closeout (`show`, `preview`, `decide`, `outbox` recovery)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from forgecruise.config import ProjectConfig, authorize_control_actor
from forgecruise.models import (
    ControlIntentKind,
    NeedsHumanGate,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecKind,
    compute_spec_sha,
    validate_relative_repo_path,
)
from forgecruise.ports import WorkspaceSandbox
from forgecruise.projections import redact_text
from forgecruise.research.budget import ResearchBudgetAllocator
from forgecruise.research.exchange import cleanup_staged_exchange
from forgecruise.research.models import (
    DiscoveryTask,
    FeasibilityTask,
    OptimizationTask,
    sha256_canonical_json,
)
from forgecruise.specs import FilesystemSpecStore, SpecNotFoundError, slugify
from forgecruise.store import ResearchAttemptRecord, RuntimeStore
from forgecruise.workspace import WorkspaceError

CLOSEOUT_TEMPLATE_VERSION = 1
_ADR_FILE_RE = re.compile(r"^(\d{4})-.*\.md$")
_PINNED_DATE_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_OVERLY_BROAD_PATHS: frozenset[str] = frozenset({"**", "*", ".", "./", "/"})
_REWRITE_TARGET_KINDS: frozenset[SpecKind] = frozenset(
    {SpecKind.FEAT, SpecKind.FIX, SpecKind.PERF, SpecKind.REFACTOR, SpecKind.SPIKE}
)
_LIVE_ATTEMPT_SUBSTATES: frozenset[str] = frozenset(
    {"staging", "launching", "executing", "collecting", "auditing"}
)


class ResearchCloseoutError(RuntimeError):
    """Base fail-closed error for research preview, decision, or outbox materialization."""


class ResearchDecisionConflictError(ResearchCloseoutError):
    """Raised when a decision conflicts with live state, outbox targets, or file digests."""


@dataclass(frozen=True)
class ResearchDocsContext:
    """Resolved external paths for research closeout (zero `cwd` fallback)."""

    specs_root: Path
    state_dir: Path
    experiments_docs_dir: Path
    adr_docs_dir: Path


@dataclass(frozen=True)
class ResearchDecisionPreview:
    """Strictly non-mutating preview pinning rendered files, digests, and `decision_sha`."""

    project_id: str
    spec_id: str
    spec_sha: str
    run_id: str
    attempt_id: str
    epoch: int
    base_oid: str
    policy_sha: str
    bundle_sha: str | None
    audit_sha: str | None
    outcome_tag: str
    action: Literal["PROMOTE", "REWRITE", "DROP", "DEFER"]
    target_kind: str | None
    reason: str
    pinned_date: str
    template_version: int
    active_revision: int
    admissible_actions: tuple[str, ...]
    reserved_spec_id: str | None
    rendered_files: Mapping[str, str]
    rendered_digests: Mapping[str, str]
    outbox_effects: tuple[dict[str, Any], ...]
    decision_sha: str
    verdict_json: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize preview for `--json` CLI output."""
        return {
            "project_id": self.project_id,
            "spec_id": self.spec_id,
            "spec_sha": self.spec_sha,
            "run_id": self.run_id,
            "attempt_id": self.attempt_id,
            "epoch": self.epoch,
            "base_oid": self.base_oid,
            "policy_sha": self.policy_sha,
            "bundle_sha": self.bundle_sha,
            "audit_sha": self.audit_sha,
            "outcome_tag": self.outcome_tag,
            "action": self.action,
            "target_kind": self.target_kind,
            "reason": self.reason,
            "pinned_date": self.pinned_date,
            "template_version": self.template_version,
            "active_revision": self.active_revision,
            "admissible_actions": list(self.admissible_actions),
            "reserved_spec_id": self.reserved_spec_id,
            "rendered_files": dict(self.rendered_files),
            "rendered_digests": dict(self.rendered_digests),
            "outbox_effects": [
                {k: v for k, v in eff.items() if k != "payload"} for eff in self.outbox_effects
            ],
            "decision_sha": self.decision_sha,
        }


@dataclass(frozen=True)
class ResearchDecisionResult:
    """Outcome of a committed and materialized research synthesis decision."""

    decision_sha: str
    action: str
    attempt_id: str
    spec_id: str
    run_id: str
    revision: int
    status: str
    created_spec_id: str | None = None
    written_files: tuple[str, ...] = ()
    run_phase: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize decision result for `--json` CLI output."""
        return {
            "decision_sha": self.decision_sha,
            "action": self.action,
            "attempt_id": self.attempt_id,
            "spec_id": self.spec_id,
            "run_id": self.run_id,
            "revision": self.revision,
            "status": self.status,
            "created_spec_id": self.created_spec_id,
            "written_files": list(self.written_files),
            "run_phase": self.run_phase,
        }


def compute_closeout_decision_sha(
    *,
    project_id: str,
    spec_sha: str,
    run_id: str,
    attempt_id: str,
    epoch: int,
    base_oid: str,
    policy_sha: str,
    bundle_sha: str | None,
    audit_sha: str | None,
    outcome_tag: str,
    action: str,
    target_kind: str | None,
    reason: str,
    rendered_digests: Mapping[str, str],
    revision: int,
) -> str:
    """Compute canonical per-action/target/reason/rendered-files `decision_sha`."""
    payload = {
        "schema_version": CLOSEOUT_TEMPLATE_VERSION,
        "project_id": project_id,
        "spec_sha": spec_sha,
        "run_id": run_id,
        "attempt_id": attempt_id,
        "epoch": int(epoch),
        "base_oid": base_oid,
        "policy_sha": policy_sha,
        "bundle_sha": bundle_sha,
        "audit_sha": audit_sha,
        "outcome_tag": outcome_tag,
        "action": action.strip().upper(),
        "target_kind": target_kind,
        "reason": reason,
        "rendered_digests": {str(k): str(v) for k, v in sorted(rendered_digests.items())},
        "revision": int(revision),
    }
    return sha256_canonical_json(payload, exclude_fields=())


def _parse_verdict_meta(attempt: ResearchAttemptRecord) -> dict[str, Any]:
    if not attempt.verdict_json:
        return {}
    try:
        parsed = json.loads(attempt.verdict_json)
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def _classify_attempt_outcome(
    attempt: ResearchAttemptRecord,
    run: RunRecord | None,
) -> tuple[str, tuple[str, ...]]:
    """Return `(outcome_tag, admissible_actions)` for an attempt awaiting decision/infra-abort."""
    meta = _parse_verdict_meta(attempt)
    if (
        run is not None
        and run.phase == RunPhase.NEEDS_HUMAN
        and run.needs_human_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED
        and attempt.substate == "awaiting_decision"
        and attempt.bundle_sha is not None
        and attempt.audit_sha is not None
    ):
        finding = str(meta.get("finding") or "invalid")
        raw_admissible = meta.get("admissible_actions")
        if isinstance(raw_admissible, list) and raw_admissible:
            admissible = tuple(str(a).upper() for a in raw_admissible)
        elif finding == "invalid":
            admissible = ("DROP", "DEFER")
        elif finding in {"falsified", "inconclusive"}:
            admissible = ("REWRITE", "DROP", "DEFER")
        else:
            admissible = ("PROMOTE", "REWRITE", "DROP", "DEFER")
        return f"audited:{finding}", admissible

    if (
        run is not None
        and run.phase == RunPhase.NEEDS_HUMAN
        and run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        and meta.get("outcome") == "infra_aborted"
        and attempt.substate not in _LIVE_ATTEMPT_SUBSTATES
    ):
        return "infra_aborted", ("DROP",)

    if meta.get("outcome") == "lookup_uncertain":
        raise ResearchCloseoutError(
            f"Research attempt {attempt.attempt_id} has unconfirmed backend state "
            "(lookup_uncertain); confirm termination via `forgecruise research cancel` first."
        )
    raise ResearchCloseoutError(
        f"Research attempt {attempt.attempt_id} (substate={attempt.substate!r}, "
        f"run_phase={run.phase.value if run else None!r}, "
        f"gate={run.needs_human_gate.value if run and run.needs_human_gate else None!r}) "
        "is not eligible for synthesis decisions."
    )


def _checked_artifact_path(path: Path) -> Path:
    """Pin the lexical path so a later symlink swap is still visible to the writer."""
    from forgecruise.ops.proposal_writer import (
        SpecProposalConflictError,
        _assert_no_symlink_ancestors,
    )

    if not path.is_absolute():
        raise ResearchDecisionConflictError(f"Research artifact path must be absolute: {path}")
    try:
        _assert_no_symlink_ancestors(path, label="research artifact")
    except SpecProposalConflictError as exc:
        raise ResearchDecisionConflictError(str(exc)) from exc
    return path


def _next_adr_number(adr_dir: Path, *, occupied_targets: set[str]) -> int:
    max_num = 0
    if adr_dir.is_dir() and not adr_dir.is_symlink():
        for entry in adr_dir.iterdir():
            m = _ADR_FILE_RE.match(entry.name)
            if m:
                max_num = max(max_num, int(m.group(1)))
    for raw_target in occupied_targets:
        name = Path(raw_target).name
        m = _ADR_FILE_RE.match(name)
        if m:
            max_num = max(max_num, int(m.group(1)))
    return max_num + 1


def _render_experiment_report(
    *,
    spec: SpecContract,
    attempt: ResearchAttemptRecord,
    outcome_tag: str,
    action: str,
    reason: str,
    pinned_date: str,
    budget_summary: Mapping[str, Any],
    trials: Sequence[Mapping[str, Any]],
    verdict_meta: Mapping[str, Any],
    reserved_spec_id: str | None = None,
) -> str:
    """Render deterministic, redacted creation-only experiment report Markdown."""
    contract = spec.research
    lines: list[str] = [
        f"# Research Experiment Report — {spec.id}: {redact_text(spec.title)}",
        "",
        f"- **Spec ID**: `{spec.id}`",
        f"- **Attempt ID**: `{attempt.attempt_id}` "
        f"(epoch `{attempt.epoch}`, run `{attempt.run_id}`)",
        f"- **Pinned Period**: `{pinned_date}`",
        f"- **Decision Action**: `{action}`",
        f"- **Outcome**: `{outcome_tag}`",
        f"- **Base OID**: `{attempt.base_oid}`",
        f"- **Policy SHA**: `{attempt.policy_sha}`",
        f"- **Bundle SHA**: `{attempt.bundle_sha or 'none'}`",
        f"- **Audit SHA**: `{attempt.audit_sha or 'none'}`",
    ]
    if reserved_spec_id:
        lines.append(f"- **Follow-Up Spec**: `{reserved_spec_id}` (`provenance_from: {spec.id}`)")
    if reason:
        lines.append(f"- **Decision Reason**: {redact_text(reason)}")

    lines.extend(["", "## Hypothesis & Framing"])
    if contract is not None:
        lines.append(f"- **Question**: {redact_text(contract.question)}")
        task = contract.task
        if isinstance(task, FeasibilityTask):
            lines.append(f"- **Baseline ($H_0$)**: {redact_text(task.baseline_h0)}")
            lines.append(f"- **Intervention ($H_1$)**: {redact_text(task.intervention_h1)}")
            lines.append(f"- **Falsifier**: {redact_text(task.falsifier)}")
        elif isinstance(task, OptimizationTask):
            lines.append(
                f"- **Optimization Metric**: `{redact_text(task.metric_name)}` "
                f"({task.direction}, unit=`{redact_text(task.unit)}`, "
                f"min_effect=`{task.min_effect}`)"
            )
        elif isinstance(task, DiscoveryTask):
            lines.append(f"- **Decision Blocked**: {redact_text(task.decision_blocked)}")
            lines.append(f"- **Source Set SHA**: `{task.source_set_sha}`")
    else:
        lines.append(
            "- Research contract no longer present in YAML (recovered from durable ledger)."
        )

    lines.extend(["", "## Quantitative Evidence"])
    metric_summary = verdict_meta.get("metric_summary")
    if isinstance(metric_summary, Mapping):
        lines.extend(
            [
                "| Metric | Direction | Baseline Mean | Candidate Mean | Effect | 95% CI |",
                "| --- | --- | ---: | ---: | ---: | --- |",
                (
                    f"| `{redact_text(str(metric_summary.get('metric_name', '-')))}` "
                    f"| `{metric_summary.get('direction', '-')}` "
                    f"| `{metric_summary.get('baseline_mean', '-')}` "
                    f"| `{metric_summary.get('candidate_mean', '-')}` "
                    f"| `{metric_summary.get('effect', '-')}` "
                    f"| `[{metric_summary.get('ci_low', '-')}, "
                    f"{metric_summary.get('ci_high', '-')}]` |"
                ),
            ]
        )
    elif outcome_tag == "infra_aborted":
        lines.append(
            "- Infrastructure abort recorded before clean audit "
            f"(`bundle_sha={attempt.bundle_sha}`, `audit_sha={attempt.audit_sha}`)."
        )
        if verdict_meta.get("reason"):
            lines.append(f"- **Infra Failure Detail**: {redact_text(str(verdict_meta['reason']))}")
    elif trials:
        lines.extend(
            [
                "| Seq | Trial ID | State | Claimed Score |",
                "| ---: | --- | --- | ---: |",
            ]
        )
        for tr in trials[:50]:
            score = tr.get("claimed_score")
            score_str = f"{score}" if score is not None else "-"
            lines.append(
                f"| {tr.get('seq', 0)} | `{redact_text(str(tr.get('trial_id', '-')))}` "
                f"| `{tr.get('state', '-')}` | `{score_str}` |"
            )
    else:
        lines.append("- No paired quantitative replay metrics recorded for this attempt.")

    lines.extend(["", "## Budget & Cost Accounting"])
    reserved = budget_summary.get("reserved", {})
    settled = budget_summary.get("settled", {})
    lines.extend(
        [
            "| Dimension | Reserved | Settled |",
            "| --- | ---: | ---: |",
        ]
    )
    for dim in ("wall_seconds", "cpu_seconds", "gpu_seconds", "tokens", "trials", "output_bytes"):
        lines.append(f"| `{dim}` | `{reserved.get(dim, 0)}` | `{settled.get(dim, 0)}` |")
    lines.append(f"- **Peak Parallelism**: `{budget_summary.get('peak_parallelism', 0)}`")

    lines.extend(["", "## Audit Rationale & Root Cause"])
    rationale = str(verdict_meta.get("rationale") or verdict_meta.get("reason") or "None recorded.")
    lines.append(redact_text(rationale))
    integrity_errors = verdict_meta.get("integrity_errors")
    if isinstance(integrity_errors, list) and integrity_errors:
        lines.append("")
        lines.append("### Integrity Findings")
        for err in integrity_errors:
            lines.append(f"- {redact_text(str(err))}")

    return redact_text("\n".join(lines).rstrip() + "\n")


def _render_proposed_adr(
    *,
    adr_num: int,
    spec: SpecContract,
    attempt: ResearchAttemptRecord,
    reserved_spec_id: str,
    reason: str,
    verdict_meta: Mapping[str, Any],
) -> str:
    """Render deterministic, redacted creation-only proposed ADR Markdown."""
    rationale = str(verdict_meta.get("rationale") or reason or "Research synthesis decision.")
    lines = [
        f"# ADR-{adr_num:04d}: Follow-Up Design from {spec.id} ({redact_text(spec.title)})",
        "",
        "- **Status**: Proposed",
        f"- **Source Research Spec**: `{spec.id}` (`attempt={attempt.attempt_id}`, "
        f"`audit_sha={attempt.audit_sha or 'none'}`)",
        f"- **Target Follow-Up Spec**: `{reserved_spec_id}`",
        "",
        "## Context",
        redact_text(spec.research.question if spec.research else spec.title),
        "",
        "## Decision",
        f"Synthesize findings from `{spec.id}` into clean `review_required` "
        f"Spec `{reserved_spec_id}`.",
        "",
        "## Rationale",
        redact_text(rationale),
    ]
    if reason:
        lines.extend(["", "## Operator Notes", redact_text(reason)])
    return redact_text("\n".join(lines).rstrip() + "\n")


def show_research_status(
    *,
    store: RuntimeStore,
    spec_store: FilesystemSpecStore,
    config: ProjectConfig,
    project_id: str,
    spec_id: str,
) -> dict[str, Any]:
    """Return read-only structured research attempt, verdict, budget, and decision telemetry."""
    norm_id = spec_id.strip().upper()
    spec = spec_store.get_spec(norm_id)
    attempts = store.list_research_attempts(project_id=project_id, spec_id=norm_id)
    latest_attempt = attempts[0] if attempts else None
    latest_run = store.get_latest_run_for_spec(norm_id)
    allocator = ResearchBudgetAllocator(store, config.research_policy, project_id=project_id)

    attempt_payload: dict[str, Any] | None = None
    decisions: list[dict[str, Any]] = []
    outbox: list[dict[str, Any]] = []
    trials: list[dict[str, Any]] = []
    budget_summary: dict[str, Any] | None = None
    admissible_actions: list[str] = []
    outcome_tag: str | None = None

    if latest_attempt is not None:
        verdict_meta = _parse_verdict_meta(latest_attempt)
        decisions = store.list_research_decisions(attempt_id=latest_attempt.attempt_id)
        trials = store.list_research_trials(latest_attempt.attempt_id)
        budget_summary = allocator.summarize_attempt_budget(latest_attempt.attempt_id)
        if decisions:
            for dec in decisions:
                outbox.extend(store.list_research_outbox(decision_sha=str(dec["decision_sha"])))
        with suppress(ResearchCloseoutError):
            outcome_tag, adm = _classify_attempt_outcome(latest_attempt, latest_run)
            admissible_actions = list(adm)
        attempt_payload = {
            "attempt_id": latest_attempt.attempt_id,
            "run_id": latest_attempt.run_id,
            "epoch": latest_attempt.epoch,
            "backend": latest_attempt.backend,
            "substate": latest_attempt.substate,
            "job_handle": latest_attempt.job_handle,
            "request_sha": latest_attempt.request_sha,
            "base_oid": latest_attempt.base_oid,
            "policy_sha": latest_attempt.policy_sha,
            "bundle_sha": latest_attempt.bundle_sha,
            "audit_sha": latest_attempt.audit_sha,
            "last_seq": latest_attempt.last_seq,
            "active_revision": latest_attempt.active_revision,
            "deadline_at": latest_attempt.deadline_at,
            "lease_until": latest_attempt.lease_until,
            "verdict": verdict_meta or None,
            "outcome_tag": outcome_tag,
            "admissible_actions": admissible_actions,
            "created_at": latest_attempt.created_at,
            "updated_at": latest_attempt.updated_at,
        }

    return {
        "project_id": project_id,
        "spec_id": spec.id,
        "title": redact_text(spec.title),
        "status": spec.status.value,
        "archived": spec.archived,
        "has_research_contract": spec.research is not None,
        "run_phase": latest_run.phase.value if latest_run else None,
        "needs_human_gate": (
            latest_run.needs_human_gate.value
            if latest_run and latest_run.needs_human_gate
            else None
        ),
        "attempt": attempt_payload,
        "attempts_count": len(attempts),
        "trials_count": len(trials),
        "budget": budget_summary,
        "decisions": [
            {
                "revision": d["revision"],
                "decision_sha": d["decision_sha"],
                "action": d["action"],
                "target_kind": d["target_kind"],
                "actor": d["actor"],
                "reason": redact_text(str(d["reason"] or "")),
                "status": d["status"],
                "created_at": d["created_at"],
                "applied_at": d["applied_at"],
            }
            for d in decisions
        ],
        "outbox": [
            {
                "decision_sha": o["decision_sha"],
                "effect_key": o["effect_key"],
                "effect_kind": o["effect_kind"],
                "canonical_target": o["canonical_target"],
                "reserved_spec_id": o["reserved_spec_id"],
                "status": o["status"],
            }
            for o in outbox
        ],
    }


def preview_research_decision(
    *,
    store: RuntimeStore,
    spec_store: FilesystemSpecStore,
    config: ProjectConfig,
    docs: ResearchDocsContext,
    project_id: str,
    spec_id: str,
    action: str,
    target_kind: SpecKind | str | None = None,
    reason: str = "",
    include_adr: bool = False,
    now_utc: datetime | None = None,
    pinned_date_override: str | None = None,
) -> ResearchDecisionPreview:
    """Build a strictly non-mutating preview pinning files, digests, and `decision_sha`."""
    norm_id = spec_id.strip().upper()
    clean_action = action.strip().upper()
    if clean_action == "PROMOTE":
        raise ResearchCloseoutError(
            "Action 'PROMOTE' is not enabled until FEAT-087 (clean-seed consumer & 0-Lessons "
            "auditor); use REWRITE, DROP, or DEFER."
        )
    if clean_action not in {"REWRITE", "DROP", "DEFER"}:
        raise ResearchCloseoutError(
            f"Unsupported research decision action {action!r}; expected rewrite, drop, or defer."
        )

    spec = spec_store.get_spec(norm_id)
    attempt = store.get_latest_research_attempt(norm_id, project_id=project_id)
    if attempt is None:
        raise ResearchCloseoutError(f"Spec {norm_id} has no research attempt to decide.")
    run = store.get_run(attempt.run_id)
    outcome_tag, admissible = _classify_attempt_outcome(attempt, run)
    if clean_action not in admissible:
        raise ResearchCloseoutError(
            f"Action {clean_action!r} is inadmissible for {norm_id} ({outcome_tag}); "
            f"admissible actions: {', '.join(admissible)}."
        )

    resolved_target_kind: SpecKind | None = None
    if clean_action == "REWRITE":
        if target_kind is None:
            resolved_target_kind = SpecKind.FEAT
        else:
            resolved_target_kind = (
                target_kind
                if isinstance(target_kind, SpecKind)
                else SpecKind(str(target_kind).strip().lower())
            )
        if resolved_target_kind not in _REWRITE_TARGET_KINDS:
            raise ResearchCloseoutError(
                f"Invalid --to target kind for REWRITE: {resolved_target_kind!r}"
            )
    elif target_kind is not None:
        raise ResearchCloseoutError(
            f"--to is only valid for action 'rewrite', not {clean_action.lower()!r}."
        )

    clean_reason = redact_text(reason.strip())
    verdict_meta = _parse_verdict_meta(attempt)
    verdict_json = attempt.verdict_json or json.dumps(
        {"outcome": outcome_tag}, sort_keys=True, ensure_ascii=False
    )
    if pinned_date_override is not None:
        clean_pinned = pinned_date_override.strip()
        if not _PINNED_DATE_RE.fullmatch(clean_pinned):
            raise ResearchCloseoutError(
                f"Invalid pinned_date {pinned_date_override!r}: expected YYYY-MM."
            )
        pinned_date = clean_pinned
    else:
        pinned_date = (now_utc or datetime.now(UTC)).strftime("%Y-%m")

    spec_sha = compute_spec_sha(spec)
    safe_spec_slug = (
        slugify(spec.slug) if spec.slug and spec.slug.strip() else spec.id.lower()
    ) or spec.id.lower()
    rendered_files: dict[str, str] = {}
    rendered_digests: dict[str, str] = {}
    outbox_effects: list[dict[str, Any]] = []
    reserved_spec_id: str | None = None

    if clean_action in {"DROP", "REWRITE"}:
        allocator = ResearchBudgetAllocator(store, config.research_policy, project_id=project_id)
        budget_summary = allocator.summarize_attempt_budget(attempt.attempt_id)
        trials = store.list_research_trials(attempt.attempt_id)

        existing_outbox = store.list_research_outbox()
        occupied_reserved_ids = {
            str(r["reserved_spec_id"]).upper()
            for r in existing_outbox
            if r.get("reserved_spec_id") and r.get("status") in {"pending", "applied"}
        }
        occupied_targets = {
            str(r["canonical_target"])
            for r in existing_outbox
            if r.get("canonical_target") and r.get("status") in {"pending", "applied"}
        }

        prepared_spec = None
        if clean_action == "REWRITE":
            from forgecruise.ops.proposal_writer import (
                SpecProposal,
                prepare_reserved_spec_proposal,
            )

            assert resolved_target_kind is not None
            rewrite_slug = (
                slugify(f"rewrite-{safe_spec_slug}")[:80].rstrip("-")
                or f"rewrite-{spec.id.lower()}"
            )
            title_suffix = f" (from {spec.id})"
            max_title_base = max(1, 160 - len(title_suffix))
            clamped_title = f"{spec.title.strip()[:max_title_base]}{title_suffix}"[:160]
            narrow_paths: list[str] = []
            for raw_path in spec.allowed_paths:
                try:
                    cleaned_path = validate_relative_repo_path(raw_path)
                except ValueError:
                    continue
                if cleaned_path in _OVERLY_BROAD_PATHS or cleaned_path.startswith("*"):
                    continue
                if cleaned_path not in narrow_paths:
                    narrow_paths.append(cleaned_path)
            if not narrow_paths:
                narrow_paths = ["src/"]
            rationale_text = str(
                verdict_meta.get("rationale")
                or clean_reason
                or f"Rewritten from research SPIKE {spec.id} ({attempt.attempt_id})."
            )
            proposal = SpecProposal(
                kind=resolved_target_kind,
                slug=rewrite_slug,
                title=clamped_title,
                target_branch=spec.target_branch,
                base_branch=spec.base_branch,
                depends_on=[],
                allowed_paths=narrow_paths,
                goal=(
                    f"Implement clean follow-up derived from research SPIKE {spec.id} "
                    f"(audit_sha={attempt.audit_sha or 'none'}; zero patch import)."
                ),
                in_scope=[
                    f"Translate validated findings from {spec.id} into clean production code.",
                    f"Reference experiment report `{pinned_date}-{spec.id}-{safe_spec_slug}.md`.",
                ],
                out_of_scope=[
                    f"Direct patch import from {spec.id} scratch artifacts.",
                ],
                acceptance_criteria=[
                    f"Human spec review approves this Spec derived from {spec.id}.",
                    "All verification and independent review checks pass cleanly.",
                ],
                rationale=rationale_text,
            )
            prepared_spec = prepare_reserved_spec_proposal(
                spec_store,
                proposal,
                watch_branch=config.default_branch,
                provenance_from=spec.id,
                extra_occupied_ids=occupied_reserved_ids,
                default_target_branch=spec.target_branch,
                max_pending_proposals=None,
                rationale_heading="## Research Provenance & Rationale",
            )
            reserved_spec_id = prepared_spec.spec.id

        # 1. Companion experiment report (ALWAYS written BEFORE spec.md!)
        report_filename = f"{pinned_date}-{spec.id}-{safe_spec_slug}.md"
        report_path = _checked_artifact_path(docs.experiments_docs_dir / report_filename)
        report_text = _render_experiment_report(
            spec=spec,
            attempt=attempt,
            outcome_tag=outcome_tag,
            action=clean_action,
            reason=clean_reason,
            pinned_date=pinned_date,
            budget_summary=budget_summary,
            trials=trials,
            verdict_meta=verdict_meta,
            reserved_spec_id=reserved_spec_id,
        )
        report_bytes = report_text.encode("utf-8")
        report_digest = hashlib.sha256(report_bytes).hexdigest()
        report_canonical = str(report_path)
        rendered_files[report_canonical] = report_text
        rendered_digests[report_canonical] = report_digest
        outbox_effects.append(
            {
                "effect_key": "01_experiment_report",
                "effect_kind": "experiment_report",
                "canonical_target": report_canonical,
                "reserved_spec_id": None,
                "expected_digest": report_digest,
                "payload": {
                    "dir": str(report_path.parent),
                    "filename": report_filename,
                    "content": report_text,
                    "pinned_date": pinned_date,
                },
            }
        )

        # 2. Optional companion proposed ADR (written BEFORE spec.md!)
        if clean_action == "REWRITE" and include_adr and reserved_spec_id is not None:
            adr_num = _next_adr_number(
                _checked_artifact_path(docs.adr_docs_dir), occupied_targets=occupied_targets
            )
            adr_filename = f"{adr_num:04d}-{safe_spec_slug}.md"
            adr_path = _checked_artifact_path(docs.adr_docs_dir / adr_filename)
            adr_text = _render_proposed_adr(
                adr_num=adr_num,
                spec=spec,
                attempt=attempt,
                reserved_spec_id=reserved_spec_id,
                reason=clean_reason,
                verdict_meta=verdict_meta,
            )
            adr_bytes = adr_text.encode("utf-8")
            adr_digest = hashlib.sha256(adr_bytes).hexdigest()
            adr_canonical = str(adr_path)
            rendered_files[adr_canonical] = adr_text
            rendered_digests[adr_canonical] = adr_digest
            outbox_effects.append(
                {
                    "effect_key": "02_adr_doc",
                    "effect_kind": "adr_doc",
                    "canonical_target": adr_canonical,
                    "reserved_spec_id": None,
                    "expected_digest": adr_digest,
                    "payload": {
                        "dir": str(adr_path.parent),
                        "filename": adr_filename,
                        "content": adr_text,
                    },
                }
            )

        # 3. Follow-up Spec proposal (effect_key '99_spec_proposal' strictly AFTER companions!)
        if prepared_spec is not None:
            spec_canonical = str(_checked_artifact_path(prepared_spec.dest_file))
            spec_text = prepared_spec.rendered_bytes.decode("utf-8")
            rendered_files[spec_canonical] = spec_text
            rendered_digests[spec_canonical] = prepared_spec.digest
            outbox_effects.append(
                {
                    "effect_key": "99_spec_proposal",
                    "effect_kind": "spec_proposal",
                    "canonical_target": spec_canonical,
                    "reserved_spec_id": prepared_spec.spec.id,
                    "expected_digest": prepared_spec.digest,
                    "payload": {
                        "dest_file": spec_canonical,
                        "reserved_spec_id": prepared_spec.spec.id,
                        "provenance_from": spec.id,
                        "content": spec_text,
                    },
                }
            )

    decision_sha = compute_closeout_decision_sha(
        project_id=project_id,
        spec_sha=spec_sha,
        run_id=attempt.run_id,
        attempt_id=attempt.attempt_id,
        epoch=attempt.epoch,
        base_oid=attempt.base_oid,
        policy_sha=attempt.policy_sha,
        bundle_sha=attempt.bundle_sha,
        audit_sha=attempt.audit_sha,
        outcome_tag=outcome_tag,
        action=clean_action,
        target_kind=resolved_target_kind.value if resolved_target_kind else None,
        reason=clean_reason,
        rendered_digests=rendered_digests,
        revision=attempt.active_revision,
    )

    return ResearchDecisionPreview(
        project_id=project_id,
        spec_id=spec.id,
        spec_sha=spec_sha,
        run_id=attempt.run_id,
        attempt_id=attempt.attempt_id,
        epoch=attempt.epoch,
        base_oid=attempt.base_oid,
        policy_sha=attempt.policy_sha,
        bundle_sha=attempt.bundle_sha,
        audit_sha=attempt.audit_sha,
        outcome_tag=outcome_tag,
        action=clean_action,  # type: ignore[arg-type]
        target_kind=resolved_target_kind.value if resolved_target_kind else None,
        reason=clean_reason,
        pinned_date=pinned_date,
        template_version=CLOSEOUT_TEMPLATE_VERSION,
        active_revision=attempt.active_revision,
        admissible_actions=admissible,
        reserved_spec_id=reserved_spec_id,
        rendered_files=rendered_files,
        rendered_digests=rendered_digests,
        outbox_effects=tuple(outbox_effects),
        decision_sha=decision_sha,
        verdict_json=verdict_json,
    )


def finalize_terminal_research_close(
    *,
    store: RuntimeStore,
    spec_store: FilesystemSpecStore,
    sandbox: WorkspaceSandbox | None,
    state_dir: Path,
    attempt: ResearchAttemptRecord,
    decision: Mapping[str, Any],
    owner: str | None = None,
    created_spec_id: str | None = None,
    written_files: Sequence[str] = (),
) -> tuple[RunRecord, ResearchAttemptRecord]:
    """Unified idempotent closeout for terminal decisions (`DROP`/`REWRITE`/`PROMOTE`).

    NEVER invoked for `DEFER`. Performs:
    1. Safe worktree / staged-exchange cleanup.
    2. Locked `archive_closed_spec(spec_id)` (`CLOSED`, never `MERGED`).
    3. Spec index sync in SQLite.
    4. `RunPhase.RESEARCH_CLOSED` + attempt `closed` + single `research.decided` event.
    """
    action = str(decision["action"]).upper()
    if action == "DEFER":
        raise ResearchCloseoutError(
            "finalize_terminal_research_close must never be called for DEFER."
        )

    run = store.get_run(attempt.run_id)
    if sandbox is not None and run is not None and run.worktree_path:
        wt_path = Path(run.worktree_path)
        if wt_path.exists() or wt_path.is_symlink():
            safe_clean = getattr(sandbox, "safe_cleanup_worktree", None)
            if callable(safe_clean):
                worktrees_root = getattr(sandbox, "worktrees_root", None)
                if worktrees_root is None or not run.head_sha:
                    raise ResearchDecisionConflictError("Missing trusted worktree cleanup metadata")
                try:
                    safe_clean(
                        wt_path,
                        expected_root=worktrees_root,
                        expected_branch=run.branch_name,
                        expected_head_sha=run.head_sha,
                        allow_dirty=True,
                    )
                except WorkspaceError as exc:
                    raise ResearchDecisionConflictError(str(exc)) from exc
            else:
                sandbox.cleanup_worktree(wt_path)

    staged_dir = state_dir / "research" / "exchanges" / attempt.attempt_id
    if staged_dir.exists() and not staged_dir.is_symlink():
        with suppress(Exception):
            cleanup_staged_exchange(staged_dir)

    from forgecruise.scheduler import ProcessFileLock

    with ProcessFileLock(state_dir / "specs.lock", mode="research_archive"):
        spec_store.archive_closed_spec(attempt.spec_id)
    store.sync_specs(spec_store.list_specs(include_archived=True))

    reason = str(decision.get("reason") or f"Research closed via {action}.")
    return store.finalize_terminal_research_close_in_store(
        attempt_id=attempt.attempt_id,
        epoch=attempt.epoch,
        run_id=attempt.run_id,
        decision_sha=str(decision["decision_sha"]),
        action=action,
        project_id=attempt.project_id,
        spec_id=attempt.spec_id,
        owner=owner,
        revision=int(decision["revision"]),
        actor=decision.get("actor"),
        reason=reason,
        created_spec_id=created_spec_id,
        written_files=written_files,
    )


def apply_research_outbox_for_decision(
    *,
    store: RuntimeStore,
    spec_store: FilesystemSpecStore,
    sandbox: WorkspaceSandbox | None,
    state_dir: Path,
    decision: Mapping[str, Any],
    attempt: ResearchAttemptRecord,
    owner: str | None = None,
) -> ResearchDecisionResult:
    """Materialize all `research_outbox` rows for one terminal decision, then close idempotently."""
    decision_sha = str(decision["decision_sha"])
    action = str(decision["action"]).upper()
    if action == "DEFER":
        raise ResearchCloseoutError("DEFER has no outbox effects.")

    rows = store.list_research_outbox(decision_sha=decision_sha)
    # Strict deterministic ordering: companion docs (`01_*`, `02_*`) before `99_spec_proposal`.
    rows_sorted = sorted(rows, key=lambda r: str(r["effect_key"]))
    written_files: list[str] = []
    created_spec_id: str | None = None
    from forgecruise.ops.proposal_writer import (
        SpecProposalConflictError,
        apply_reserved_spec_proposal,
        write_create_only_markdown_artifact,
    )

    for row in rows_sorted:
        effect_key = str(row["effect_key"])
        effect_kind = str(row["effect_kind"])
        expected_digest = str(row["expected_digest"] or "")
        payload = json.loads(str(row["payload_json"] or "{}"))
        if str(row.get("status") or "") == "applied":
            canonical_target = row.get("canonical_target")
            if isinstance(canonical_target, str) and canonical_target:
                written_files.append(canonical_target)
            if effect_kind == "spec_proposal" and payload.get("reserved_spec_id"):
                created_spec_id = str(payload["reserved_spec_id"])
            continue

        if effect_kind in {"experiment_report", "adr_doc"}:
            target_dir = Path(str(payload["dir"]))
            filename = str(payload["filename"])
            content_bytes = str(payload["content"]).encode("utf-8")
            try:
                target_path, _created = write_create_only_markdown_artifact(
                    target_dir,
                    filename=filename,
                    content_bytes=content_bytes,
                    expected_digest=expected_digest,
                )
            except SpecProposalConflictError as exc:
                raise ResearchDecisionConflictError(str(exc)) from exc
            written_files.append(str(target_path))
            store.mark_research_outbox_applied(decision_sha, effect_key)
        elif effect_kind == "spec_proposal":
            dest_file = Path(str(payload["dest_file"]))
            reserved_id = str(payload["reserved_spec_id"])
            provenance_from = payload.get("provenance_from")
            content_bytes = str(payload["content"]).encode("utf-8")
            try:
                spec_path, _created = apply_reserved_spec_proposal(
                    spec_store,
                    state_dir=state_dir,
                    reserved_spec_id=reserved_id,
                    dest_file=dest_file,
                    rendered_bytes=content_bytes,
                    expected_digest=expected_digest,
                    expected_provenance_from=str(provenance_from) if provenance_from else None,
                    lock_mode="research_outbox_spec",
                )
            except SpecProposalConflictError as exc:
                raise ResearchDecisionConflictError(str(exc)) from exc
            created_spec_id = reserved_id
            written_files.append(str(spec_path))
            store.mark_research_outbox_applied(decision_sha, effect_key)
        else:
            raise ResearchCloseoutError(f"Unsupported research_outbox effect_kind: {effect_kind!r}")

    closed_run, _closed_att = finalize_terminal_research_close(
        store=store,
        spec_store=spec_store,
        sandbox=sandbox,
        state_dir=state_dir,
        attempt=attempt,
        decision=decision,
        owner=owner,
        created_spec_id=created_spec_id,
        written_files=written_files,
    )
    return ResearchDecisionResult(
        decision_sha=decision_sha,
        action=action,
        attempt_id=attempt.attempt_id,
        spec_id=attempt.spec_id,
        run_id=attempt.run_id,
        revision=int(decision["revision"]),
        status="applied",
        created_spec_id=created_spec_id,
        written_files=tuple(written_files),
        run_phase=closed_run.phase.value,
    )


def recover_pending_research_outbox(
    *,
    store: RuntimeStore,
    spec_store: FilesystemSpecStore,
    sandbox: WorkspaceSandbox | None,
    state_dir: Path,
    project_id: str | None = None,
) -> list[ResearchDecisionResult]:
    """Startup-resumed pending terminal outbox recovery independent of `RunPhase`.

    Never runs terminal archival for `DEFER` (which settles atomically with zero outbox rows).
    """
    pending_decisions = store.list_pending_terminal_research_decisions(project_id=project_id)
    results: list[ResearchDecisionResult] = []
    for dec in pending_decisions:
        attempt = store.get_research_attempt(str(dec["attempt_id"]))
        if attempt is None:
            continue
        owner: str | None = None
        with suppress(Exception):
            owner = spec_store.get_spec(attempt.spec_id).owner
        try:
            res = apply_research_outbox_for_decision(
                store=store,
                spec_store=spec_store,
                sandbox=sandbox,
                state_dir=state_dir,
                decision=dec,
                attempt=attempt,
                owner=owner,
            )
        except (
            ResearchCloseoutError,
            ValueError,
            WorkspaceError,
            OSError,
            SpecNotFoundError,
        ) as exc:
            store.halt_research_outbox(attempt, str(dec["decision_sha"]), str(exc))
            continue
        results.append(res)
    return results


def decide_research_spec(
    *,
    store: RuntimeStore,
    spec_store: FilesystemSpecStore,
    config: ProjectConfig,
    docs: ResearchDocsContext,
    sandbox: WorkspaceSandbox | None,
    project_id: str,
    spec_id: str,
    action: str,
    expected_revision: int,
    expected_decision_sha: str,
    target_kind: SpecKind | str | None = None,
    reason: str = "",
    actor: str | None = None,
    include_adr: bool = False,
    now_utc: datetime | None = None,
    pinned_date_override: str | None = None,
    check_no_live_job: Any | None = None,
) -> ResearchDecisionResult:
    """Revalidate live state, commit immutable decision + outbox atomically, and materialize."""
    authorized_actor = authorize_control_actor(config, ControlIntentKind.RESEARCH_DECIDE, actor)
    norm_id = spec_id.strip().upper()
    clean_sha = expected_decision_sha.strip().lower()
    clean_action = action.strip().upper()
    if clean_action == "PROMOTE":
        raise ResearchCloseoutError(
            "Action 'PROMOTE' is not enabled until FEAT-087 (clean-seed consumer & 0-Lessons "
            "auditor); use REWRITE, DROP, or DEFER."
        )
    if clean_action not in {"REWRITE", "DROP", "DEFER"}:
        raise ResearchCloseoutError(
            f"Unsupported research decision action: {action!r}. Expected rewrite, drop, or defer."
        )
    resolved_target_kind: SpecKind | None = None
    if clean_action == "REWRITE":
        if target_kind is None:
            raise ResearchCloseoutError("Action 'REWRITE' requires `--to <kind>` (e.g. feat).")
        resolved_target_kind = (
            target_kind
            if isinstance(target_kind, SpecKind)
            else SpecKind(str(target_kind).strip().lower())
        )
        if resolved_target_kind not in _REWRITE_TARGET_KINDS:
            raise ResearchCloseoutError(
                f"Invalid --to target kind for REWRITE: {resolved_target_kind!r}"
            )
    elif target_kind is not None:
        raise ResearchCloseoutError(
            f"--to is only valid for action 'rewrite', not {clean_action.lower()!r}."
        )
    if pinned_date_override is not None and not _PINNED_DATE_RE.fullmatch(
        pinned_date_override.strip()
    ):
        raise ResearchCloseoutError(
            f"Invalid pinned_date {pinned_date_override!r}: expected YYYY-MM."
        )
    clean_reason = redact_text(reason.strip())

    # Check if this exact `decision_sha` was already committed (crash-idempotent replay).
    existing_decisions = store.list_research_decisions()
    matched_existing = next(
        (d for d in existing_decisions if str(d["decision_sha"]) == clean_sha), None
    )
    if matched_existing is not None:
        existing_att = store.get_research_attempt(str(matched_existing["attempt_id"]))
        expected_tk = resolved_target_kind.value if resolved_target_kind else None
        existing_tk = matched_existing.get("target_kind")
        if (
            existing_att is None
            or existing_att.project_id != project_id
            or existing_att.spec_id != norm_id
            or str(matched_existing["action"]).upper() != clean_action
            or int(matched_existing["revision"]) != int(expected_revision) + 1
            or (existing_tk or None) != expected_tk
            or str(matched_existing.get("reason") or "") != clean_reason
        ):
            raise ResearchDecisionConflictError(
                f"decision_sha {clean_sha!r} does not match requested project/spec/action/"
                "revision/target_kind/reason."
            )
        if str(matched_existing["action"]).upper() == "DEFER":
            run = store.get_run(existing_att.run_id)
            return ResearchDecisionResult(
                decision_sha=clean_sha,
                action="DEFER",
                attempt_id=existing_att.attempt_id,
                spec_id=existing_att.spec_id,
                run_id=existing_att.run_id,
                revision=int(matched_existing["revision"]),
                status=str(matched_existing["status"]),
                run_phase=run.phase.value if run else None,
            )
        if str(matched_existing["status"]) == "applied" and existing_att.substate == "closed":
            run = store.get_run(existing_att.run_id)
            outbox_rows = store.list_research_outbox(decision_sha=clean_sha)
            written_files = tuple(
                str(r["canonical_target"]) for r in outbox_rows if r.get("canonical_target")
            )
            created_spec_id = next(
                (str(r["reserved_spec_id"]) for r in outbox_rows if r.get("reserved_spec_id")),
                None,
            )
            return ResearchDecisionResult(
                decision_sha=clean_sha,
                action=clean_action,
                attempt_id=existing_att.attempt_id,
                spec_id=existing_att.spec_id,
                run_id=existing_att.run_id,
                revision=int(matched_existing["revision"]),
                status="applied",
                created_spec_id=created_spec_id,
                written_files=written_files,
                run_phase=run.phase.value if run else RunPhase.RESEARCH_CLOSED.value,
            )
        owner = None
        with suppress(Exception):
            owner = spec_store.get_spec(norm_id).owner
        return apply_research_outbox_for_decision(
            store=store,
            spec_store=spec_store,
            sandbox=sandbox,
            state_dir=docs.state_dir,
            decision=matched_existing,
            attempt=existing_att,
            owner=owner,
        )

    preview = preview_research_decision(
        store=store,
        spec_store=spec_store,
        config=config,
        docs=docs,
        project_id=project_id,
        spec_id=norm_id,
        action=action,
        target_kind=target_kind,
        reason=reason,
        include_adr=include_adr,
        now_utc=now_utc,
        pinned_date_override=pinned_date_override,
    )
    if preview.active_revision != int(expected_revision):
        raise ResearchDecisionConflictError(
            f"Revision mismatch for {norm_id} ({preview.attempt_id}): "
            f"expected --revision {expected_revision}, live active_revision is "
            f"{preview.active_revision}. Re-run `forgecruise research preview`."
        )
    if preview.decision_sha != clean_sha:
        raise ResearchDecisionConflictError(
            f"decision_sha mismatch for {norm_id} ({preview.attempt_id}): "
            f"expected {clean_sha}, computed {preview.decision_sha}. "
            "Re-run `forgecruise research preview` with identical options."
        )

    attempt = store.get_research_attempt(preview.attempt_id)
    if attempt is None:
        raise ResearchCloseoutError(f"Research attempt {preview.attempt_id} disappeared.")
    if callable(check_no_live_job):
        check_no_live_job(attempt)

    spec = spec_store.get_spec(norm_id)
    try:
        dec_row, _outbox_rows, _created = store.commit_research_decision(
            attempt_id=preview.attempt_id,
            epoch=preview.epoch,
            expected_revision=preview.active_revision,
            decision_sha=preview.decision_sha,
            action=preview.action,
            target_kind=preview.target_kind,
            actor=authorized_actor,
            reason=preview.reason,
            verdict_json=preview.verdict_json,
            rendered_digests=preview.rendered_digests,
            outbox_rows=preview.outbox_effects,
            project_id=project_id,
            spec_id=norm_id,
            run_id=preview.run_id,
            owner=spec.owner,
        )
    except Exception as exc:
        raise ResearchDecisionConflictError(str(exc)) from exc

    if preview.action == "DEFER":
        live_run = store.get_run(preview.run_id)
        return ResearchDecisionResult(
            decision_sha=preview.decision_sha,
            action="DEFER",
            attempt_id=preview.attempt_id,
            spec_id=norm_id,
            run_id=preview.run_id,
            revision=int(dec_row["revision"]),
            status="applied",
            run_phase=live_run.phase.value if live_run else None,
        )

    refreshed_attempt = store.get_research_attempt(preview.attempt_id) or attempt
    return apply_research_outbox_for_decision(
        store=store,
        spec_store=spec_store,
        sandbox=sandbox,
        state_dir=docs.state_dir,
        decision=dec_row,
        attempt=refreshed_attempt,
        owner=spec.owner,
    )
