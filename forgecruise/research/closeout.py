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
from forgecruise.harness.lessons import LES_FILENAME_RE, LessonValidationError
from forgecruise.models import (
    ControlIntentKind,
    NeedsHumanGate,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecKind,
    SpecStatus,
    compute_spec_sha,
    is_anchored_non_global_glob,
    validate_relative_repo_path,
)
from forgecruise.ports import WorkspaceSandbox
from forgecruise.projections import redact_research_text, redact_text
from forgecruise.research.budget import ResearchBudgetAllocator
from forgecruise.research.exchange import cleanup_staged_exchange
from forgecruise.research.models import (
    DIGEST_RE,
    DiscoveryTask,
    FeasibilityTask,
    OptimizationTask,
    ResearchSeedBinding,
    sha256_canonical_json,
)
from forgecruise.research.seed import (
    ResearchSeedError,
    evaluate_seed_patch_readonly,
    read_verified_seed_blob,
)
from forgecruise.specs import FilesystemSpecStore, SpecNotFoundError, slugify
from forgecruise.store import ResearchAttemptRecord, RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox, WorkspaceError

CLOSEOUT_TEMPLATE_VERSION = 1
DEFAULT_RESEARCH_LESSON_REVIEW_DAYS = 90
_ADR_FILE_RE = re.compile(r"^(\d{4})-.*\.md$")
_PINNED_DATE_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_OVERLY_BROAD_PATHS: frozenset[str] = frozenset({"**", "*", ".", "./", "/"})
_REWRITE_TARGET_KINDS: frozenset[SpecKind] = frozenset(
    {SpecKind.FEAT, SpecKind.FIX, SpecKind.PERF, SpecKind.REFACTOR, SpecKind.SPIKE}
)
_PROMOTE_TARGET_KINDS: frozenset[SpecKind] = frozenset(
    {SpecKind.FEAT, SpecKind.FIX, SpecKind.PERF, SpecKind.REFACTOR}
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
    lessons_dir: Path | None = None

    def resolved_lessons_dir(self) -> Path:
        return self.lessons_dir if self.lessons_dir is not None else (self.specs_root / "lessons")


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
    reserved_lesson_id: str | None = None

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
            "reserved_lesson_id": self.reserved_lesson_id,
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
    created_lesson_id: str | None = None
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
            "created_lesson_id": self.created_lesson_id,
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
    auditor_report_sha: str | None = None,
    skeptic_report_sha: str | None = None,
) -> str:
    """Compute canonical per-action/target/reason/rendered-files `decision_sha`."""
    payload: dict[str, Any] = {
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
    if auditor_report_sha is not None:
        payload["auditor_report_sha"] = auditor_report_sha
    if skeptic_report_sha is not None:
        payload["skeptic_report_sha"] = skeptic_report_sha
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
    outcome_display = (
        f"PROMOTED -> {reserved_spec_id}"
        if action.upper() == "PROMOTE" and reserved_spec_id
        else outcome_tag
    )
    lines: list[str] = [
        f"# Research Experiment Report — {spec.id}: {redact_text(spec.title)}",
        "",
        f"- **Spec ID**: `{spec.id}`",
        f"- **Attempt ID**: `{attempt.attempt_id}` "
        f"(epoch `{attempt.epoch}`, run `{attempt.run_id}`)",
        f"- **Pinned Period**: `{pinned_date}`",
        f"- **Decision Action**: `{action}`",
        f"- **Outcome**: `{outcome_display}`",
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


def _render_spike_evidence(
    *,
    spec: SpecContract,
    attempt: ResearchAttemptRecord,
    reserved_spec_id: str,
    seed_patch_sha: str,
    verdict_meta: Mapping[str, Any],
) -> str:
    """Render deterministic plain-language companion `spike-evidence.md` for `PROMOTE`."""
    contract = spec.research
    lines: list[str] = [
        f"# Spike Evidence Summary — {spec.id} -> {reserved_spec_id}",
        "",
        f"- **Source Research Spec**: `{spec.id}` ({redact_text(spec.title)})",
        f"- **Source Attempt ID**: `{attempt.attempt_id}` (epoch `{attempt.epoch}`)",
        f"- **Target Delivery Spec**: `{reserved_spec_id}`",
        f"- **Pinned Base OID**: `{attempt.base_oid}`",
        f"- **Bundle SHA**: `{attempt.bundle_sha or 'none'}`",
        f"- **Audit SHA**: `{attempt.audit_sha or 'none'}`",
        f"- **Auditor Report SHA**: `{attempt.auditor_report_sha or 'none'}`",
        f"- **Skeptic Report SHA**: `{attempt.skeptic_report_sha or 'none'}`",
        f"- **Seed Patch SHA**: `{seed_patch_sha}`",
        "",
        "## Hypothesis ($H_0$ / $H_1$) & Research Question",
    ]
    if contract is not None:
        lines.append(f"- **Question**: {redact_text(contract.question)}")
        task = contract.task
        if isinstance(task, FeasibilityTask):
            lines.append(f"- **Baseline ($H_0$)**: {redact_text(task.baseline_h0)}")
            lines.append(f"- **Intervention ($H_1$)**: {redact_text(task.intervention_h1)}")
            lines.append(f"- **Falsifier**: {redact_text(task.falsifier)}")
        elif isinstance(task, OptimizationTask):
            lines.append(
                f"- **Objective ($H_1$ vs $H_0$)**: {task.direction} "
                f"`{redact_text(task.metric_name)}` "
                f"(unit=`{redact_text(task.unit)}`, min_effect=`{task.min_effect}`)"
            )
    else:
        lines.append("- Research framing recovered from durable audit ledger.")

    lines.extend(["", "## Observed Independent Replay Summary"])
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
    else:
        lines.append("- No paired quantitative replay summary recorded.")

    lines.extend(["", "## 0-Lessons Evidence Audit & Skeptic Summary"])
    if verdict_meta.get("auditor_summary"):
        lines.append(f"- **Auditor**: {redact_text(str(verdict_meta['auditor_summary']))}")
    if verdict_meta.get("skeptic_summary"):
        lines.append(f"- **Skeptic**: {redact_text(str(verdict_meta['skeptic_summary']))}")
    rationale = str(verdict_meta.get("rationale") or "")
    if rationale:
        lines.append(f"- **Audit Rationale**: {redact_text(rationale)}")
    return redact_text("\n".join(lines).rstrip() + "\n")


def _derive_anchored_lesson_globs(spec: SpecContract) -> list[str]:
    """Derive anchored non-global path globs from `spec.allowed_paths`."""
    globs: list[str] = []
    for raw_path in spec.allowed_paths:
        try:
            cleaned = validate_relative_repo_path(raw_path)
        except ValueError:
            continue
        candidate = f"{cleaned.rstrip('/')}/**" if cleaned.endswith("/") else cleaned
        if not is_anchored_non_global_glob(candidate):
            continue
        if candidate not in globs:
            globs.append(candidate)
    return globs


def _extract_falsified_counterexample(verdict_meta: Mapping[str, Any]) -> str | None:
    """Return concrete counterexample evidence for a confirmed `falsified` verdict, else None."""
    parts: list[str] = []
    metric_summary = verdict_meta.get("metric_summary")
    if isinstance(metric_summary, Mapping):
        for key in ("falsifiers_triggered", "critical_slice_regressions"):
            raw_items = metric_summary.get(key)
            if isinstance(raw_items, list):
                for item in raw_items:
                    text = str(item).strip()
                    if text:
                        parts.append(redact_text(text))
    if parts:
        return "; ".join(parts)[:1000]
    rationale = str(verdict_meta.get("rationale") or "").strip()
    if rationale:
        return redact_text(rationale)[:1000]
    return None


def _build_applicability_condition(
    spec: SpecContract,
    verdict_meta: Mapping[str, Any],
) -> str:
    """Build bounded non-blank applicability condition for a research negative Lesson."""
    contract = spec.research
    if contract is not None:
        task = contract.task
        if isinstance(task, FeasibilityTask):
            cond = (
                f"Applies when considering '{task.intervention_h1}' against baseline "
                f"'{task.baseline_h0}' (falsifier: {task.falsifier})."
            )
            return redact_text(cond).strip()[:512]
        if isinstance(task, OptimizationTask):
            cond = (
                f"Applies when optimizing '{task.metric_name}' ({task.direction}, "
                f"min_effect={task.min_effect} {task.unit}) for: {contract.question}"
            )
            return redact_text(cond).strip()[:512]
        return redact_text(f"Applies when investigating: {contract.question}").strip()[:512]
    rationale = str(verdict_meta.get("rationale") or spec.title).strip()
    return redact_text(f"Applies to changes matching {spec.id}: {rationale}").strip()[:512]


def _extract_occupied_lesson_ids(outbox_rows: Sequence[Mapping[str, Any]]) -> set[str]:
    occupied: set[str] = set()
    for row in outbox_rows:
        if row.get("status") not in {"pending", "applied"}:
            continue
        target = row.get("canonical_target")
        if isinstance(target, str) and target:
            match = LES_FILENAME_RE.match(Path(target).name)
            if match:
                occupied.add(f"LES-{int(match.group(1)):03d}")
        raw_payload = row.get("payload_json")
        if isinstance(raw_payload, str) and raw_payload:
            with suppress(ValueError, TypeError):
                parsed = json.loads(raw_payload)
                if isinstance(parsed, dict) and isinstance(parsed.get("reserved_lesson_id"), str):
                    occupied.add(str(parsed["reserved_lesson_id"]).strip().upper())
    return occupied


def _validate_promote_preconditions(
    *,
    spec: SpecContract,
    attempt: ResearchAttemptRecord,
    verdict_meta: Mapping[str, Any],
    docs: ResearchDocsContext,
    sandbox: WorkspaceSandbox | None,
    narrow_paths: list[str],
) -> tuple[str, bytes]:
    """Fail-closed validation of all clean-seed `PROMOTE` preconditions and `git apply --check`."""
    if verdict_meta.get("finding") != "supported":
        raise ResearchCloseoutError(
            f"PROMOTE requires audited finding='supported', got {verdict_meta.get('finding')!r}."
        )
    if verdict_meta.get("reusable_patch") is not True:
        raise ResearchCloseoutError(
            f"PROMOTE requires verdict.reusable_patch == True for {spec.id} ({attempt.attempt_id})."
        )
    if (spec.research is not None and spec.research.stage_two != "none") or verdict_meta.get(
        "promote_blocked_by_stage_two"
    ) is True:
        raise ResearchCloseoutError(
            f"PROMOTE is blocked for {spec.id}: stage_two external attestation is required."
        )
    if (
        not attempt.bundle_sha
        or not attempt.audit_sha
        or not attempt.auditor_report_sha
        or not attempt.skeptic_report_sha
        or not DIGEST_RE.fullmatch(attempt.auditor_report_sha)
        or not DIGEST_RE.fullmatch(attempt.skeptic_report_sha)
        or verdict_meta.get("evidence_audit_complete") is not True
    ):
        raise ResearchCloseoutError(
            f"PROMOTE requires completed deterministic + 0-Lessons evidence audit & skeptic "
            f"reports for {spec.id} ({attempt.attempt_id}); audit is incomplete."
        )
    raw_patch_sha = verdict_meta.get("finalist_patch_sha")
    if not isinstance(raw_patch_sha, str) or not DIGEST_RE.fullmatch(raw_patch_sha.strip().lower()):
        raise ResearchCloseoutError(
            f"PROMOTE requires a verified finalist_patch_sha on {spec.id} ({attempt.attempt_id})."
        )
    seed_patch_sha = raw_patch_sha.strip().lower()
    if not narrow_paths:
        raise ResearchCloseoutError(
            f"PROMOTE requires non-empty narrow allowed_paths on {spec.id}."
        )
    if not isinstance(sandbox, GitWorktreeSandbox):
        raise ResearchCloseoutError(
            "Clean-seed PROMOTE requires a GitWorktreeSandbox to validate clean "
            "`git apply --check` and hard path boundaries against pinned base_oid."
        )
    try:
        patch_bytes = read_verified_seed_blob(
            docs.state_dir,
            attempt_id=attempt.attempt_id,
            seed_patch_sha=seed_patch_sha,
        )
    except ResearchSeedError as exc:
        raise ResearchCloseoutError(str(exc)) from exc

    check_spec = spec.model_copy(
        update={
            "allowed_paths": list(narrow_paths),
            "authorized_protected_paths": [],
        }
    )
    boundary_check, apply_err, _tree_oid = evaluate_seed_patch_readonly(
        sandbox,
        base_oid=attempt.base_oid,
        spec=check_spec,
        patch_bytes=patch_bytes,
    )
    if apply_err is not None:
        raise ResearchCloseoutError(
            f"Clean-seed PROMOTE failed clean `git apply --check` against {attempt.base_oid}: "
            f"{apply_err}"
        )
    if boundary_check is None or not boundary_check.passed:
        detail = boundary_check.reason if boundary_check is not None else "missing boundary check"
        raise ResearchCloseoutError(
            f"Clean-seed PROMOTE failed zero-waiver hard boundary check: {detail}"
        )
    return seed_patch_sha, patch_bytes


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
            "auditor_report_sha": latest_attempt.auditor_report_sha,
            "skeptic_report_sha": latest_attempt.skeptic_report_sha,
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


def _verify_attempt_spec(spec: SpecContract, attempt: ResearchAttemptRecord) -> str:
    spec_sha = compute_spec_sha(spec)
    if spec_sha != attempt.spec_sha:
        raise ResearchDecisionConflictError(
            f"Spec {spec.id} changed since research attempt {attempt.attempt_id} "
            "was approved (spec_sha mismatch)."
        )
    return spec_sha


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
    sandbox: WorkspaceSandbox | None = None,
) -> ResearchDecisionPreview:
    """Build a strictly non-mutating preview pinning files, digests, and `decision_sha`."""
    norm_id = spec_id.strip().upper()
    clean_action = action.strip().upper()
    if clean_action not in {"PROMOTE", "REWRITE", "DROP", "DEFER"}:
        raise ResearchCloseoutError(
            f"Unsupported research decision action {action!r}; "
            "expected promote, rewrite, drop, or defer."
        )

    spec = spec_store.get_spec(norm_id)
    attempt = store.get_latest_research_attempt(norm_id, project_id=project_id)
    if attempt is None:
        raise ResearchCloseoutError(f"Spec {norm_id} has no research attempt to decide.")
    spec_sha = _verify_attempt_spec(spec, attempt)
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
    elif clean_action == "PROMOTE":
        if target_kind is None:
            resolved_target_kind = SpecKind.FEAT
        else:
            resolved_target_kind = (
                target_kind
                if isinstance(target_kind, SpecKind)
                else SpecKind(str(target_kind).strip().lower())
            )
        if resolved_target_kind not in _PROMOTE_TARGET_KINDS:
            raise ResearchCloseoutError(
                f"Invalid --to target kind for PROMOTE: {resolved_target_kind!r}; "
                "expected feat, fix, perf, or refactor."
            )
    elif target_kind is not None:
        raise ResearchCloseoutError(
            f"--to is only valid for action 'promote' or 'rewrite', not {clean_action.lower()!r}."
        )

    clean_reason = redact_research_text(reason.strip())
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

    safe_spec_slug = (
        slugify(spec.slug) if spec.slug and spec.slug.strip() else spec.id.lower()
    ) or spec.id.lower()
    rendered_files: dict[str, str] = {}
    rendered_digests: dict[str, str] = {}
    outbox_effects: list[dict[str, Any]] = []
    reserved_spec_id: str | None = None
    reserved_lesson_id: str | None = None

    if clean_action in {"DROP", "REWRITE", "PROMOTE"}:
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
        occupied_lesson_ids = _extract_occupied_lesson_ids(existing_outbox)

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

        prepared_spec = None
        seed_binding_obj: ResearchSeedBinding | None = None
        evidence_text: str | None = None
        evidence_digest: str | None = None
        evidence_path: Path | None = None
        prepared_lesson = None

        if clean_action == "PROMOTE":
            from forgecruise.ops.proposal_writer import (
                SpecProposal,
                _next_batch_spec_id,
                prepare_reserved_spec_proposal,
            )

            assert resolved_target_kind is not None
            seed_patch_sha, _patch_bytes = _validate_promote_preconditions(
                spec=spec,
                attempt=attempt,
                verdict_meta=verdict_meta,
                docs=docs,
                sandbox=sandbox,
                narrow_paths=narrow_paths,
            )
            assert attempt.audit_sha is not None

            all_specs = spec_store.list_specs(include_archived=True)
            all_occupied_ids = {s.id for s in all_specs} | occupied_reserved_ids
            reserved_spec_id = _next_batch_spec_id(
                spec_store, resolved_target_kind, all_occupied_ids
            )
            promote_slug = (
                slugify(f"promote-{safe_spec_slug}")[:80].rstrip("-")
                or f"promote-{spec.id.lower()}"
            )
            title_suffix = f" (from {spec.id})"
            max_title_base = max(1, 160 - len(title_suffix))
            clamped_title = f"{spec.title.strip()[:max_title_base]}{title_suffix}"[:160]

            # Companion `spike-evidence.md` rendered FIRST so its SHA-256 binds into `seed_binding`.
            evidence_text = _render_spike_evidence(
                spec=spec,
                attempt=attempt,
                reserved_spec_id=reserved_spec_id,
                seed_patch_sha=seed_patch_sha,
                verdict_meta=verdict_meta,
            )
            evidence_digest = hashlib.sha256(evidence_text.encode("utf-8")).hexdigest()
            seed_binding_obj = ResearchSeedBinding(
                source_spec_id=spec.id,
                source_attempt_id=attempt.attempt_id,
                audit_sha=attempt.audit_sha,
                base_oid=attempt.base_oid,
                seed_patch_sha=seed_patch_sha,
                evidence_sha=evidence_digest,
            )
            rationale_text = str(
                verdict_meta.get("rationale")
                or clean_reason
                or f"Promoted clean seed from research SPIKE {spec.id} ({attempt.attempt_id})."
            )
            proposal = SpecProposal(
                kind=resolved_target_kind,
                slug=promote_slug,
                title=clamped_title,
                target_branch=spec.target_branch,
                base_branch=spec.base_branch,
                depends_on=[],
                allowed_paths=narrow_paths,
                goal=(
                    f"Harden and deliver verified clean seed promoted from research SPIKE "
                    f"{spec.id} (attempt={attempt.attempt_id}, audit_sha={attempt.audit_sha})."
                ),
                in_scope=[
                    f"Import verified immutable seed patch (`{seed_patch_sha[:12]}`) onto fresh "
                    "initial delivery checkout before first coding turn.",
                    "Harden production code quality, error handling, edge cases, and tests.",
                    "Review companion `spike-evidence.md` alongside full base-to-head diff.",
                ],
                out_of_scope=[
                    "Unrelated refactors outside `allowed_paths`.",
                    "Bypassing fresh delivery independent review or `verify_cmd`.",
                ],
                acceptance_criteria=[
                    f"Human spec review approves this seeded Spec promoted from {spec.id}.",
                    "Verified seed applies cleanly onto pinned `base_oid` with zero boundary "
                    "violations.",
                    "Fresh delivery Independent Review and full `verify_cmd` pass cleanly.",
                ],
                rationale=rationale_text,
            )
            hardening_checklist = (
                "Verify imported seed behavior against `spike-evidence.md` claims and edge cases.",
                "Add focused regression tests without weakening any existing assertions.",
                "Ensure full base-to-head diff satisfies Independent Review and `verify_cmd`.",
            )
            prepared_spec = prepare_reserved_spec_proposal(
                spec_store,
                proposal,
                watch_branch=config.default_branch,
                reserved_spec_id=reserved_spec_id,
                provenance_from=spec.id,
                seed_binding=seed_binding_obj,
                hardening_checklist=hardening_checklist,
                extra_occupied_ids=occupied_reserved_ids,
                default_target_branch=spec.target_branch,
                max_pending_proposals=None,
                rationale_heading="## Research Provenance & Rationale",
            )
            reserved_spec_id = prepared_spec.spec.id
            evidence_path = _checked_artifact_path(
                prepared_spec.dest_file.parent / "spike-evidence.md"
            )

        elif clean_action == "REWRITE":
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
            rewrite_paths = list(narrow_paths) if narrow_paths else ["src/"]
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
                allowed_paths=rewrite_paths,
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

        elif (
            clean_action == "DROP"
            and verdict_meta.get("finding") == "falsified"
            and attempt.audit_sha is not None
            and DIGEST_RE.fullmatch(attempt.audit_sha)
        ):
            # Distill a scoped `candidate` Lesson ONLY on confirmed `falsified` outcomes
            # with a concrete counterexample and anchored non-global path globs.
            counterexample = _extract_falsified_counterexample(verdict_meta)
            anchored_globs = _derive_anchored_lesson_globs(spec)
            if counterexample and anchored_globs:
                from forgecruise.ops.proposal_writer import prepare_reserved_candidate_lesson

                lessons_dir = _checked_artifact_path(docs.resolved_lessons_dir())
                deterministic_created_at = str(verdict_meta.get("audited_at") or attempt.created_at)
                app_cond = _build_applicability_condition(spec, verdict_meta)
                lesson_title = f"Avoid falsified approach from {spec.id}: {spec.title}"[:160]
                lesson_cue = f"Modifying {', '.join(anchored_globs[:3])} (see {spec.id})"
                lesson_guidance = (
                    f"Research SPIKE {spec.id} falsified this approach under independent "
                    f"confirmation replay (audit_sha={attempt.audit_sha[:12]}). "
                    f"Do not re-introduce this intervention without invalidating the "
                    f"applicability condition."
                )
                prepared_lesson = prepare_reserved_candidate_lesson(
                    lessons_dir,
                    title=lesson_title,
                    applies_to_kinds=[
                        SpecKind.FEAT,
                        SpecKind.FIX,
                        SpecKind.REFACTOR,
                        SpecKind.PERF,
                    ],
                    path_globs=anchored_globs,
                    cue=lesson_cue,
                    guidance=lesson_guidance,
                    counterexample=counterexample,
                    provenance_spec_id=spec.id,
                    provenance_audit_sha=attempt.audit_sha,
                    applicability_condition=app_cond,
                    created_at=deterministic_created_at,
                    review_after_days=DEFAULT_RESEARCH_LESSON_REVIEW_DAYS,
                    source_run_id=attempt.run_id,
                    extra_occupied_ids=occupied_lesson_ids,
                )
                reserved_lesson_id = prepared_lesson.lesson.id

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

        # 2. Companion `spike-evidence.md` for `PROMOTE` (written strictly BEFORE `spec.md`!)
        if (
            clean_action == "PROMOTE"
            and evidence_path is not None
            and evidence_text is not None
            and evidence_digest is not None
        ):
            ev_canonical = str(evidence_path)
            rendered_files[ev_canonical] = evidence_text
            rendered_digests[ev_canonical] = evidence_digest
            outbox_effects.append(
                {
                    "effect_key": "02_spike_evidence",
                    "effect_kind": "spike_evidence",
                    "canonical_target": ev_canonical,
                    "reserved_spec_id": None,
                    "expected_digest": evidence_digest,
                    "payload": {
                        "dir": str(evidence_path.parent),
                        "filename": "spike-evidence.md",
                        "content": evidence_text,
                    },
                }
            )

        # 3. Optional companion proposed ADR (written BEFORE `spec.md`!)
        if clean_action in {"REWRITE", "PROMOTE"} and include_adr and reserved_spec_id is not None:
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
                    "effect_key": "03_adr_doc" if clean_action == "PROMOTE" else "02_adr_doc",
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

        # 4. Distilled negative-knowledge candidate Lesson for confirmed `falsified` `DROP`!
        if prepared_lesson is not None and attempt.audit_sha is not None:
            lesson_canonical = str(_checked_artifact_path(prepared_lesson.dest_file))
            lesson_text = prepared_lesson.rendered_bytes.decode("utf-8")
            rendered_files[lesson_canonical] = lesson_text
            rendered_digests[lesson_canonical] = prepared_lesson.digest
            outbox_effects.append(
                {
                    "effect_key": f"05_research_lesson:{attempt.audit_sha[:16]}",
                    "effect_kind": "research_lesson",
                    "canonical_target": lesson_canonical,
                    "reserved_spec_id": None,
                    "expected_digest": prepared_lesson.digest,
                    "payload": {
                        "lessons_dir": str(prepared_lesson.dest_file.parent),
                        "dest_file": lesson_canonical,
                        "reserved_lesson_id": prepared_lesson.lesson.id,
                        "provenance_spec_id": spec.id,
                        "provenance_audit_sha": attempt.audit_sha,
                        "content": lesson_text,
                    },
                }
            )

        # 5. Follow-up Spec proposal (effect_key '99_spec_proposal' strictly AFTER companions!)
        if prepared_spec is not None:
            spec_canonical = str(_checked_artifact_path(prepared_spec.dest_file))
            spec_text = prepared_spec.rendered_bytes.decode("utf-8")
            rendered_files[spec_canonical] = spec_text
            rendered_digests[spec_canonical] = prepared_spec.digest
            spec_payload: dict[str, Any] = {
                "dest_file": spec_canonical,
                "reserved_spec_id": prepared_spec.spec.id,
                "provenance_from": spec.id,
                "content": spec_text,
            }
            if seed_binding_obj is not None:
                spec_payload["seed_binding"] = seed_binding_obj.model_dump(mode="json")
            outbox_effects.append(
                {
                    "effect_key": "99_spec_proposal",
                    "effect_kind": "spec_proposal",
                    "canonical_target": spec_canonical,
                    "reserved_spec_id": prepared_spec.spec.id,
                    "expected_digest": prepared_spec.digest,
                    "payload": spec_payload,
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
        auditor_report_sha=attempt.auditor_report_sha,
        skeptic_report_sha=attempt.skeptic_report_sha,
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
        reserved_lesson_id=reserved_lesson_id,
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
        _verify_outbox_source(spec_store, attempt)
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


def _verify_outbox_source(spec_store: FilesystemSpecStore, attempt: ResearchAttemptRecord) -> None:
    spec = spec_store.get_spec(attempt.spec_id)
    if spec.archived and spec.status == SpecStatus.CLOSED:
        # A crash after archival can leave the SQLite decision pending.
        spec = spec.model_copy(update={"archived": False, "status": SpecStatus.READY})
    _verify_attempt_spec(spec, attempt)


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

    _verify_outbox_source(spec_store, attempt)
    rows = store.list_research_outbox(decision_sha=decision_sha)
    # Strict deterministic ordering: companion docs (`01_*`, `02_*`, `03_*`, `05_*`) before
    # `99_spec_proposal`.
    rows_sorted = sorted(rows, key=lambda r: str(r["effect_key"]))
    written_files: list[str] = []
    created_spec_id: str | None = None
    created_lesson_id: str | None = None
    from forgecruise.ops.proposal_writer import (
        SpecProposalConflictError,
        apply_reserved_candidate_lesson,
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
            if effect_kind == "research_lesson" and payload.get("reserved_lesson_id"):
                created_lesson_id = str(payload["reserved_lesson_id"])
            continue

        if effect_kind in {"experiment_report", "adr_doc", "spike_evidence"}:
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
        elif effect_kind == "research_lesson":
            lessons_dir = Path(str(payload["lessons_dir"]))
            dest_file = Path(str(payload["dest_file"]))
            reserved_lid = str(payload["reserved_lesson_id"])
            content_bytes = str(payload["content"]).encode("utf-8")
            try:
                lesson_path, _created = apply_reserved_candidate_lesson(
                    lessons_dir,
                    state_dir=state_dir,
                    reserved_lesson_id=reserved_lid,
                    dest_file=dest_file,
                    rendered_bytes=content_bytes,
                    expected_digest=expected_digest,
                    lock_mode="research_outbox_lesson",
                )
            except (SpecProposalConflictError, LessonValidationError) as exc:
                raise ResearchDecisionConflictError(str(exc)) from exc
            created_lesson_id = reserved_lid
            written_files.append(str(lesson_path))
            store.mark_research_outbox_applied(decision_sha, effect_key)
        elif effect_kind == "spec_proposal":
            dest_file = Path(str(payload["dest_file"]))
            reserved_id = str(payload["reserved_spec_id"])
            provenance_from = payload.get("provenance_from")
            raw_seed_binding = payload.get("seed_binding")
            expected_seed_binding = (
                ResearchSeedBinding.model_validate(raw_seed_binding)
                if isinstance(raw_seed_binding, Mapping)
                else None
            )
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
                    expected_seed_binding=expected_seed_binding,
                    lock_mode="research_outbox_spec",
                    validate_source=lambda: _verify_outbox_source(spec_store, attempt),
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
        created_lesson_id=created_lesson_id,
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
    if clean_action not in {"PROMOTE", "REWRITE", "DROP", "DEFER"}:
        raise ResearchCloseoutError(
            f"Unsupported research decision action: {action!r}. "
            "Expected promote, rewrite, drop, or defer."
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
    elif clean_action == "PROMOTE":
        if target_kind is None:
            raise ResearchCloseoutError(
                "Action 'PROMOTE' requires `--to <kind>` (feat, fix, perf, or refactor)."
            )
        resolved_target_kind = (
            target_kind
            if isinstance(target_kind, SpecKind)
            else SpecKind(str(target_kind).strip().lower())
        )
        if resolved_target_kind not in _PROMOTE_TARGET_KINDS:
            raise ResearchCloseoutError(
                f"Invalid --to target kind for PROMOTE: {resolved_target_kind!r}; "
                "expected feat, fix, perf, or refactor."
            )
    elif target_kind is not None:
        raise ResearchCloseoutError(
            f"--to is only valid for action 'promote' or 'rewrite', not {clean_action.lower()!r}."
        )
    if pinned_date_override is not None and not _PINNED_DATE_RE.fullmatch(
        pinned_date_override.strip()
    ):
        raise ResearchCloseoutError(
            f"Invalid pinned_date {pinned_date_override!r}: expected YYYY-MM."
        )
    clean_reason = redact_research_text(reason.strip())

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
            created_lesson_id: str | None = None
            for ob_row in outbox_rows:
                if ob_row.get("effect_kind") == "research_lesson":
                    with suppress(ValueError, TypeError):
                        pl = json.loads(str(ob_row.get("payload_json") or "{}"))
                        if isinstance(pl, dict) and pl.get("reserved_lesson_id"):
                            created_lesson_id = str(pl["reserved_lesson_id"])
            return ResearchDecisionResult(
                decision_sha=clean_sha,
                action=clean_action,
                attempt_id=existing_att.attempt_id,
                spec_id=existing_att.spec_id,
                run_id=existing_att.run_id,
                revision=int(matched_existing["revision"]),
                status="applied",
                created_spec_id=created_spec_id,
                created_lesson_id=created_lesson_id,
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
        sandbox=sandbox,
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
    _verify_attempt_spec(spec, attempt)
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
