"""Dedicated 0-Lessons Headless Evidence Auditor & Skeptic for Research Attempts.

Enforces strict Epistemic Isolation:
- Compiles a sealed, redacted evidence packet containing ONLY the contract question,
  evaluation plan summary (zero `holdout_labels`), observed independent replay
  measurements, bounded sanitized excerpts (redacted before truncation), and candidate
  diff/citations — explicitly excluding author chat, `specs/lessons/`, prior synthesis
  recommendations, and secrets.
- Uses a dedicated strict-JSON headless subprocess adapter (`codex` / `agy` via probed
  read-only flags and `runners/_protocol.py`), never overloading `ReviewRequest ->
  ReviewResult` and strictly rejecting `OrcaAgentRunner`.
- Executes Auditor and Skeptic in separate fresh read-only temporary directories.
- Enforces deterministic control-plane veto precedence: deterministic `invalid` /
  `falsified` / `inconclusive` vetoes can never be upgraded by LLM opinions; any
  incomplete or timed-out pass marks audit incomplete and blocks `PROMOTE` fail-closed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from forgecruise.config import RunnerKind
from forgecruise.detect import RunnerCapabilities, build_probe_env, probe_runner_capabilities
from forgecruise.models import ReasoningEffort, SpecContract, utc_now_iso
from forgecruise.projections import redact_payload, redact_text
from forgecruise.research.audit import (
    DiscoveryClaim,
    ReplayEvaluationPlan,
    ResearchAuditResult,
)
from forgecruise.research.exchange import (
    ExchangeError,
    SealedArtifactBundle,
    _open_regular_file_nofollow_bounded,
)
from forgecruise.research.models import (
    DiscoveryTask,
    FeasibilityTask,
    OptimizationTask,
    ResearchRequest,
    ResearchVerdict,
    sha256_canonical_json,
)
from forgecruise.runners._protocol import (
    DEFAULT_AGENT_IDLE_TIMEOUT_SEC,
    DEFAULT_REVIEW_TIMEOUT_SEC,
    RunnerExecutionError,
    RunnerPolicyRefusalError,
    RunnerTimeoutError,
    RunnerUnavailableError,
    SubprocessFn,
    _export_runner_json_schema,
    bound_runner_diagnostic,
    classify_spawn_os_error,
    extract_final_json_object,
    extract_provider_refusal_metadata,
    format_runner_error_message,
    format_timeout_partial_output,
    invocation_error,
    is_executable_missing_or_unexecutable,
)
from forgecruise.workspace import (
    build_sanitized_env,
    combine_stop_events,
    run_subprocess_bounded,
)

MAX_EVIDENCE_REPORT_EXCERPT_CHARS = 8000
MAX_EVIDENCE_DIFF_EXCERPT_CHARS = 12000
MAX_EVIDENCE_BLOB_READ_BYTES = 512 * 1024

_FINDING_SEVERITY_RANK: dict[str, int] = {
    "supported": 0,
    "framed": 0,
    "inconclusive": 1,
    "falsified": 2,
    "invalid": 3,
}

FindingLiteral = Literal["framed", "supported", "falsified", "inconclusive", "invalid"]
ActionLiteral = Literal["PROMOTE", "REWRITE", "DROP", "DEFER"]


class EvidenceAuditConfigError(ValueError):
    """Raised when an unsupported/non-isolated runner (such as Orca) is configured."""


class EvidenceAuditFinding(BaseModel):
    """Structured defect or methodological warning emitted by the 0-Lessons Evidence Auditor."""

    model_config = ConfigDict(extra="forbid")

    category: Literal[
        "leakage",
        "missing_scenario",
        "citation_error",
        "confounding",
        "claim_scope",
        "reproducibility",
        "boundary",
        "other",
    ]
    severity: Literal["blocker", "major", "minor", "info"]
    title: str = Field(min_length=1, max_length=240)
    detail: str = Field(default="", max_length=2000)
    evidence_ref: str = Field(default="", max_length=240)


class EvidenceAuditReport(BaseModel):
    """Strict JSON schema report emitted by the headless 0-Lessons Evidence Auditor."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["complete", "incomplete"]
    verdict: FindingLiteral
    reusable_patch_recommended: bool = False
    summary: str = Field(min_length=1, max_length=2000)
    claim_scope_assessment: str = Field(default="", max_length=1000)
    findings: list[EvidenceAuditFinding] = Field(default_factory=list)
    incomplete_reason: str | None = Field(default=None, max_length=500)


class EvidenceSkepticChallenge(BaseModel):
    """Independent adversarial challenge emitted by the 0-Lessons Evidence Skeptic."""

    model_config = ConfigDict(extra="forbid")

    category: Literal[
        "leakage",
        "missing_scenario",
        "citation_error",
        "confounding",
        "claim_scope",
        "other",
    ]
    severity: Literal["blocker", "major", "minor"]
    title: str = Field(min_length=1, max_length=240)
    detail: str = Field(default="", max_length=2000)
    sustained: bool = True


class EvidenceSkepticReport(BaseModel):
    """Strict JSON schema report emitted by the independent 0-Lessons Evidence Skeptic."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["complete", "incomplete"]
    agrees_with_verdict: bool = Field(strict=True)
    recommended_downgrade: Literal["none", "inconclusive", "falsified", "invalid"] = "none"
    summary: str = Field(min_length=1, max_length=2000)
    challenges: list[EvidenceSkepticChallenge] = Field(default_factory=list)
    incomplete_reason: str | None = Field(default=None, max_length=500)


EVIDENCE_AUDIT_JSON_SCHEMA: str = _export_runner_json_schema(
    EvidenceAuditReport, openai_strict=False
)
CODEX_EVIDENCE_AUDIT_JSON_SCHEMA: str = _export_runner_json_schema(
    EvidenceAuditReport, openai_strict=True
)
EVIDENCE_SKEPTIC_JSON_SCHEMA: str = _export_runner_json_schema(
    EvidenceSkepticReport, openai_strict=False
)
CODEX_EVIDENCE_SKEPTIC_JSON_SCHEMA: str = _export_runner_json_schema(
    EvidenceSkepticReport, openai_strict=True
)


class EvidencePacket(BaseModel):
    """Sealed, redacted 0-Lessons evidence packet handed to Auditor & Skeptic."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    packet_version: Literal[1] = 1
    spec_id: str
    attempt_id: str
    epoch: int
    base_oid: str
    bundle_sha: str
    deterministic_audit_sha: str
    deterministic_finding: FindingLiteral
    deterministic_rationale: str
    question: str
    task_mode: Literal["A", "B", "C"]
    task_summary: dict[str, Any] = Field(default_factory=dict)
    evaluation_plan_summary: dict[str, Any] | None = None
    metric_summary: dict[str, Any] | None = None
    bounded_report_excerpt: str = ""
    candidate_diff_excerpt: str = ""
    citations: list[dict[str, Any]] = Field(default_factory=list)
    integrity_errors: list[str] = Field(default_factory=list)
    promote_blocked_by_stage_two: bool = False

    def compute_sha(self) -> str:
        """Compute canonical SHA-256 digest of this sealed evidence packet."""
        return sha256_canonical_json(self, exclude_fields=())


@dataclass(frozen=True)
class CombinedEvidenceAuditResult:
    """Final control-plane verdict combining deterministic replay + 0-Lessons Auditor & Skeptic."""

    verdict: ResearchVerdict
    admissible_actions: tuple[ActionLiteral, ...]
    deterministic_audit_sha: str
    packet_sha: str
    auditor_report: EvidenceAuditReport | None
    skeptic_report: EvidenceSkepticReport | None
    auditor_report_sha: str | None
    skeptic_report_sha: str | None
    evidence_audit_complete: bool
    incomplete_reasons: tuple[str, ...] = ()
    integrity_errors: tuple[str, ...] = ()
    finalist_patch_sha: str | None = None
    promote_blocked_by_stage_two: bool = False
    audited_at: str = ""

    def to_verdict_payload(
        self,
        *,
        metric_summary_dict: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Serialize verdict & 0-Lessons evidence audit metadata for `research_attempts`."""
        payload: dict[str, Any] = {
            "bundle_sha": self.verdict.bundle_sha,
            "audit_sha": self.verdict.audit_sha,
            "deterministic_audit_sha": self.deterministic_audit_sha,
            "packet_sha": self.packet_sha,
            "auditor_report_sha": self.auditor_report_sha,
            "skeptic_report_sha": self.skeptic_report_sha,
            "evidence_audit_complete": self.evidence_audit_complete,
            "incomplete_reasons": [redact_text(r) for r in self.incomplete_reasons],
            "finding": self.verdict.finding,
            "rationale": redact_text(self.verdict.rationale),
            "reusable_patch": self.verdict.reusable_patch,
            "finalist_patch_sha": self.finalist_patch_sha,
            "admissible_actions": list(self.admissible_actions),
            "integrity_errors": [redact_text(e) for e in self.integrity_errors],
            "promote_blocked_by_stage_two": self.promote_blocked_by_stage_two,
            "audited_at": self.audited_at or utc_now_iso(),
        }
        if self.auditor_report is not None:
            payload["auditor_summary"] = redact_text(self.auditor_report.summary)
            payload["auditor_verdict"] = self.auditor_report.verdict
            payload["auditor_findings_count"] = len(self.auditor_report.findings)
        if self.skeptic_report is not None:
            payload["skeptic_summary"] = redact_text(self.skeptic_report.summary)
            payload["skeptic_agrees"] = self.skeptic_report.agrees_with_verdict
            payload["skeptic_downgrade"] = self.skeptic_report.recommended_downgrade
            payload["skeptic_challenges_count"] = len(self.skeptic_report.challenges)
        if metric_summary_dict is not None:
            payload["metric_summary"] = redact_payload(dict(metric_summary_dict))
        return payload


@runtime_checkable
class EvidenceSchemaRunner(Protocol):
    """Dedicated headless strict-JSON schema runner protocol (NOT `AgentRunner.run_review`)."""

    def run_schema_pass(
        self,
        *,
        prompt: str,
        json_schema: str,
        openai_strict_schema: str,
        role_label: str,
        timeout_sec: float | None = None,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Run one isolated read-only strict-JSON pass and return the parsed JSON object."""


def _redact_and_bound(raw_text: str, *, max_chars: int) -> str:
    """Redact the COMPLETE raw payload BEFORE splitting or truncating (`LES-012`)."""
    redacted = redact_text(raw_text.replace("\x00", "\\x00"))
    stripped = redacted.strip()
    if len(stripped) <= max_chars:
        return stripped
    return stripped[: max(0, max_chars - 24)].rstrip() + "\n...[truncated]..."


def _read_sealed_blob_text(
    sealed_bundle: SealedArtifactBundle,
    digest: str | None,
    *,
    max_chars: int,
    max_bytes: int = MAX_EVIDENCE_BLOB_READ_BYTES,
) -> str:
    """Safely read and redact a sealed controller blob without following symlinks."""
    if not digest:
        return ""
    blob_path = sealed_bundle.blob_paths.get(digest)
    if blob_path is None or not blob_path.exists():
        return ""
    try:
        raw_bytes = _open_regular_file_nofollow_bounded(
            blob_path,
            max_bytes=max_bytes,
            reject_hardlinks=False,
        )
    except (ExchangeError, OSError):
        return ""
    raw_text = raw_bytes.decode("utf-8", errors="replace")
    return _redact_and_bound(raw_text, max_chars=max_chars)


def compile_sealed_evidence_packet(
    *,
    request: ResearchRequest,
    spec: SpecContract,
    sealed_bundle: SealedArtifactBundle,
    deterministic_audit: ResearchAuditResult,
    evaluation_plan: ReplayEvaluationPlan | None = None,
    discovery_claim: DiscoveryClaim | None = None,
) -> EvidencePacket:
    """Compile a strictly 0-Lessons, secret-redacted evidence packet from sealed artifacts.

    Explicitly excludes:
    - `specs/lessons/` (zero lessons are accepted or referenced)
    - author chat / scratch transcripts
    - prior synthesis recommendations
    - `holdout_labels` from `ReplayEvaluationPlan`
    """
    _ = spec  # Only contract fields pinned in `request` are exposed.
    contract = request.contract
    task = contract.task

    if isinstance(task, FeasibilityTask):
        task_summary: dict[str, Any] = {
            "baseline_h0": _redact_and_bound(task.baseline_h0, max_chars=1000),
            "intervention_h1": _redact_and_bound(task.intervention_h1, max_chars=1000),
            "falsifier": _redact_and_bound(task.falsifier, max_chars=1000),
            "evaluation_plan_sha": task.evaluation_plan_sha,
        }
    elif isinstance(task, OptimizationTask):
        task_summary = {
            "metric_name": redact_text(task.metric_name),
            "unit": redact_text(task.unit),
            "direction": task.direction,
            "min_effect": task.min_effect,
            "evaluation_plan_sha": task.evaluation_plan_sha,
        }
    elif isinstance(task, DiscoveryTask):
        task_summary = {
            "decision_blocked": _redact_and_bound(task.decision_blocked, max_chars=1000),
            "source_set_sha": task.source_set_sha,
            "rubric_sha": task.rubric_sha,
        }
    else:  # pragma: no cover - exhaustive discriminated union
        task_summary = {}

    # Public evaluation plan summary ONLY — NEVER include `holdout_labels`!
    eval_summary: dict[str, Any] | None = None
    if evaluation_plan is not None:
        eval_summary = {
            "plan_id": redact_text(evaluation_plan.plan_id),
            "metric_name": redact_text(evaluation_plan.metric_name),
            "unit": redact_text(evaluation_plan.unit),
            "direction": evaluation_plan.direction,
            "min_effect": evaluation_plan.min_effect,
            "critical_slice_max_regression": evaluation_plan.critical_slice_max_regression,
            "falsifier_threshold": evaluation_plan.falsifier_threshold,
            "hardware_profile": redact_text(evaluation_plan.hardware_profile),
            "scenarios": [
                {
                    "scenario_id": redact_text(s.scenario_id),
                    "slice_name": redact_text(s.slice_name),
                    "critical": s.critical,
                    "seeds": list(s.seeds),
                }
                for s in evaluation_plan.scenarios
            ],
        }

    metric_summary_dict: dict[str, Any] | None = None
    if deterministic_audit.metric_summary is not None:
        ms = deterministic_audit.metric_summary
        metric_summary_dict = {
            "metric_name": redact_text(ms.metric_name),
            "unit": redact_text(ms.unit),
            "direction": ms.direction,
            "baseline_mean": ms.baseline_mean,
            "candidate_mean": ms.candidate_mean,
            "effect": ms.effect,
            "ci_low": ms.ci_low,
            "ci_high": ms.ci_high,
            "baseline_invocations": ms.baseline_invocations,
            "candidate_invocations": ms.candidate_invocations,
            "critical_slice_regressions": [redact_text(s) for s in ms.critical_slice_regressions],
            "falsifiers_triggered": [redact_text(s) for s in ms.falsifiers_triggered],
            "paired_results": [
                {
                    "scenario_id": redact_text(pr.scenario_id),
                    "seed": pr.seed,
                    "slice_name": redact_text(pr.slice_name),
                    "critical": pr.critical,
                    "baseline_ok": pr.baseline_score.ok,
                    "baseline_value": pr.baseline_score.value,
                    "candidate_ok": pr.candidate_score.ok,
                    "candidate_value": pr.candidate_score.value,
                    "improvement": pr.improvement,
                }
                for pr in ms.paired_results[:64]
            ],
        }

    citations: list[dict[str, Any]] = []
    if discovery_claim is not None:
        for cit in discovery_claim.citations[:64]:
            citations.append(
                {
                    "path": redact_text(cit.path),
                    "start_line": cit.start_line,
                    "end_line": cit.end_line,
                    "excerpt": (
                        _redact_and_bound(cit.excerpt, max_chars=400)
                        if cit.excerpt is not None
                        else None
                    ),
                }
            )

    # The no-follow reader rejects oversized files outright. Read within the
    # sealing quota, then redact the entire payload before limiting prompt text.
    report_excerpt = _read_sealed_blob_text(
        sealed_bundle,
        sealed_bundle.bundle.report_sha,
        max_bytes=request.effective_budget.output_bytes,
        max_chars=MAX_EVIDENCE_REPORT_EXCERPT_CHARS,
    )
    diff_excerpt = _read_sealed_blob_text(
        sealed_bundle,
        sealed_bundle.bundle.finalist_patch_sha,
        max_bytes=request.effective_budget.output_bytes,
        max_chars=MAX_EVIDENCE_DIFF_EXCERPT_CHARS,
    )

    return EvidencePacket(
        spec_id=request.spec_id,
        attempt_id=request.attempt_id,
        epoch=request.epoch,
        base_oid=request.base_oid,
        bundle_sha=sealed_bundle.bundle_sha,
        deterministic_audit_sha=deterministic_audit.verdict.audit_sha,
        deterministic_finding=deterministic_audit.verdict.finding,
        deterministic_rationale=_redact_and_bound(
            deterministic_audit.verdict.rationale, max_chars=2000
        ),
        question=_redact_and_bound(contract.question, max_chars=2000),
        task_mode=task.mode,
        task_summary=task_summary,
        evaluation_plan_summary=eval_summary,
        metric_summary=metric_summary_dict,
        bounded_report_excerpt=report_excerpt,
        candidate_diff_excerpt=diff_excerpt,
        citations=citations,
        integrity_errors=[
            _redact_and_bound(err, max_chars=500) for err in deterministic_audit.integrity_errors
        ],
        promote_blocked_by_stage_two=deterministic_audit.promote_blocked_by_stage_two,
    )


def build_evidence_auditor_prompt(packet: EvidencePacket) -> str:
    """Build the strictly 0-Lessons Evidence Auditor prompt over the sealed evidence packet."""
    packet_json = json.dumps(packet.model_dump(mode="json"), indent=2, sort_keys=True)
    return (
        "You are an independent, epistemically isolated Evidence Auditor.\n"
        "You have ZERO access to engineering lessons, author chat, or prior synthesis "
        "recommendations. Audit ONLY the sealed evidence packet below.\n\n"
        "Rules:\n"
        "1. NEVER upgrade a deterministic veto (`invalid`, `falsified`, `inconclusive`) to "
        "`supported` or `framed`.\n"
        "2. Check for data/label leakage, missing required scenarios, bogus or unsupported "
        "citations, confounding variables, overfitting, and overclaimed scope.\n"
        "3. Recommend `reusable_patch_recommended: true` ONLY when `verdict == 'supported'`, "
        "a clean candidate diff excerpt is present, and no blocker/major integrity or leakage "
        "issues exist.\n"
        "4. Emit ONLY a single JSON object matching the required EvidenceAuditReport schema.\n\n"
        "## Sealed Evidence Packet (JSON)\n"
        f"```json\n{packet_json}\n```\n"
    )


def build_evidence_skeptic_prompt(
    packet: EvidencePacket,
    auditor_report: EvidenceAuditReport,
) -> str:
    """Build the strictly 0-Lessons independent Skeptic prompt in a fresh read-only context."""
    packet_json = json.dumps(packet.model_dump(mode="json"), indent=2, sort_keys=True)
    redacted_auditor = {
        "status": auditor_report.status,
        "verdict": auditor_report.verdict,
        "reusable_patch_recommended": auditor_report.reusable_patch_recommended,
        "summary": _redact_and_bound(auditor_report.summary, max_chars=1200),
        "claim_scope_assessment": _redact_and_bound(
            auditor_report.claim_scope_assessment, max_chars=600
        ),
        "findings": [
            {
                "category": f.category,
                "severity": f.severity,
                "title": redact_text(f.title),
                "detail": _redact_and_bound(f.detail, max_chars=500),
                "evidence_ref": redact_text(f.evidence_ref),
            }
            for f in auditor_report.findings[:20]
        ],
    }
    auditor_json = json.dumps(redacted_auditor, indent=2, sort_keys=True)
    return (
        "You are an independent, adversarial Evidence Skeptic running in a separate fresh "
        "read-only context with ZERO access to engineering lessons or author chat.\n\n"
        "Your job is to stress-test the Auditor's conclusion against the sealed evidence packet "
        "for: (1) leakage, (2) missing scenarios, (3) bogus citations, (4) confounding, and "
        "(5) overbroad claim scope.\n\n"
        "Rules:\n"
        "1. NEVER upgrade a deterministic veto (`invalid`, `falsified`, `inconclusive`).\n"
        "2. If you uncover a sustained blocker/major defect that undermines the verdict, set "
        "`agrees_with_verdict: false` and `recommended_downgrade` to `'inconclusive'`, "
        "`'falsified'`, or `'invalid'`.\n"
        "3. Emit ONLY a single JSON object matching the required EvidenceSkepticReport schema.\n\n"
        "## Sealed Evidence Packet (JSON)\n"
        f"```json\n{packet_json}\n```\n\n"
        "## Auditor Report Summary (JSON)\n"
        f"```json\n{auditor_json}\n```\n"
    )


class MockEvidenceSchemaAdapter:
    """Deterministic in-memory 0-Lessons evidence schema adapter for `MockRunner` tests."""

    def __init__(
        self,
        *,
        auditor_override: Mapping[str, Any] | None = None,
        skeptic_override: Mapping[str, Any] | None = None,
    ) -> None:
        self._auditor_override = dict(auditor_override) if auditor_override is not None else None
        self._skeptic_override = dict(skeptic_override) if skeptic_override is not None else None
        self.calls: list[dict[str, Any]] = []

    def run_schema_pass(
        self,
        *,
        prompt: str,
        json_schema: str,
        openai_strict_schema: str,
        role_label: str,
        timeout_sec: float | None = None,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        _ = (json_schema, openai_strict_schema, timeout_sec)
        if stop_event is not None and stop_event.is_set():
            raise RunnerExecutionError(f"{role_label} cancelled by stop_event")
        self.calls.append({"role_label": role_label, "prompt": prompt})

        det_finding: str = "inconclusive"
        has_diff = False
        try:
            start = prompt.find("```json\n")
            if start != -1:
                end = prompt.find("\n```", start + 8)
                if end != -1:
                    parsed = json.loads(prompt[start + 8 : end])
                    if isinstance(parsed, dict):
                        det_finding = str(parsed.get("deterministic_finding") or "inconclusive")
                        has_diff = bool(str(parsed.get("candidate_diff_excerpt") or "").strip())
        except ValueError:
            pass

        if role_label == "evidence_auditor":
            if self._auditor_override is not None:
                return dict(self._auditor_override)
            return {
                "status": "complete",
                "verdict": det_finding,
                "reusable_patch_recommended": det_finding == "supported" and has_diff,
                "summary": (
                    f"0-Lessons evidence audit verified deterministic finding={det_finding}."
                ),
                "claim_scope_assessment": "Claim scope matches observed replay evidence.",
                "findings": [],
                "incomplete_reason": None,
            }

        if self._skeptic_override is not None:
            return dict(self._skeptic_override)
        return {
            "status": "complete",
            "agrees_with_verdict": True,
            "recommended_downgrade": "none",
            "summary": (
                f"0-Lessons skeptic confirmed no leakage or confounding for finding={det_finding}."
            ),
            "challenges": [],
            "incomplete_reason": None,
        }


class HeadlessEvidenceSchemaAdapter:
    """Dedicated headless read-only strict-JSON schema subprocess adapter (`codex` / `agy`).

    Strictly rejects `OrcaAgentRunner` / `RunnerKind.ORCA` and runs every pass inside a
    fresh isolated empty temporary working directory with zero `specs/lessons/` access.
    """

    def __init__(
        self,
        *,
        runner_kind: RunnerKind,
        binary: str | None = None,
        model: str | None = None,
        effort: ReasoningEffort | None = None,
        timeout_sec: int = DEFAULT_REVIEW_TIMEOUT_SEC,
        agent_idle_timeout_sec: int = DEFAULT_AGENT_IDLE_TIMEOUT_SEC,
        capabilities: RunnerCapabilities | None = None,
        subprocess_fn: SubprocessFn | None = None,
        stop_event: threading.Event | None = None,
        supports_output_schema: bool | None = None,
    ) -> None:
        if runner_kind == RunnerKind.ORCA:
            raise EvidenceAuditConfigError(
                "OrcaAgentRunner is strictly forbidden for 0-Lessons evidence audit and "
                "skeptic passes; configure headless `codex` or `antigravity`."
            )
        if runner_kind not in {RunnerKind.CODEX, RunnerKind.ANTIGRAVITY}:
            raise EvidenceAuditConfigError(
                f"HeadlessEvidenceSchemaAdapter supports only `codex` or `antigravity`, "
                f"got {runner_kind.value!r}."
            )
        self.runner_kind = runner_kind
        default_bin = "codex" if runner_kind == RunnerKind.CODEX else "agy"
        raw_bin = binary or default_bin
        self.binary = shutil.which(raw_bin) or raw_bin
        self.model = model.strip() if isinstance(model, str) and model.strip() else None
        self.effort = effort
        self.timeout_sec = max(1, int(timeout_sec))
        self.agent_idle_timeout_sec = max(0, int(agent_idle_timeout_sec))
        self._capabilities = capabilities
        self._subprocess_fn = subprocess_fn
        self._stop_event = stop_event
        self._supports_output_schema_cached: bool | None = supports_output_schema

    @classmethod
    def from_agent_runner(cls, runner: Any) -> EvidenceSchemaRunner:
        """Build a dedicated 0-Lessons schema adapter from an `AgentRunner` (rejecting Orca)."""
        from forgecruise.ade.orca import OrcaAgentRunner
        from forgecruise.runners.antigravity import AntigravityRunner
        from forgecruise.runners.codex import CodexRunner

        if isinstance(runner, OrcaAgentRunner) or (
            getattr(runner, "runner_kind", None) == RunnerKind.ORCA
        ):
            raise EvidenceAuditConfigError(
                "OrcaAgentRunner is strictly forbidden for 0-Lessons evidence audit and "
                "skeptic passes; configure headless `codex` or `antigravity`."
            )
        if isinstance(runner, EvidenceSchemaRunner):
            return runner
        if isinstance(runner, CodexRunner):
            return cls(
                runner_kind=RunnerKind.CODEX,
                binary=runner.codex_bin,
                model=runner.model,
                effort=runner.effort,
                timeout_sec=runner.review_timeout_sec,
                agent_idle_timeout_sec=runner.agent_idle_timeout_sec,
                capabilities=runner._capabilities,
                subprocess_fn=runner._runner_fn,
                stop_event=runner._stop_event,
            )
        if isinstance(runner, AntigravityRunner):
            return cls(
                runner_kind=RunnerKind.ANTIGRAVITY,
                binary=runner.agy_bin,
                model=runner.model,
                effort=runner.effort,
                timeout_sec=runner.review_timeout_sec,
                agent_idle_timeout_sec=runner.agent_idle_timeout_sec,
                capabilities=runner._capabilities,
                subprocess_fn=runner._runner_fn,
                stop_event=runner._stop_event,
            )
        raise EvidenceAuditConfigError(
            f"Unsupported runner {type(runner).__name__!r} for 0-Lessons evidence audit; "
            "expected CodexRunner, AntigravityRunner, or EvidenceSchemaRunner."
        )

    def _probe_capabilities(self) -> RunnerCapabilities:
        if self._capabilities is not None:
            return self._capabilities
        if self._subprocess_fn is not None:
            if self.runner_kind == RunnerKind.CODEX:
                return RunnerCapabilities(
                    runner=RunnerKind.CODEX.value,
                    binary=self.binary,
                    available=True,
                    coding_flags=[],
                    review_flags=["--sandbox", "read-only"],
                    supports_readonly_review=True,
                    requires_explicit_consent=False,
                    error=None,
                )
            return RunnerCapabilities(
                runner=RunnerKind.ANTIGRAVITY.value,
                binary=self.binary,
                available=True,
                coding_flags=["--dangerously-skip-permissions"],
                review_flags=["--sandbox"],
                supports_readonly_review=True,
                requires_explicit_consent=True,
                error=None,
            )
        return probe_runner_capabilities(self.runner_kind, binary=self.binary)

    def _codex_supports_output_schema(self) -> bool:
        if self._supports_output_schema_cached is not None:
            return self._supports_output_schema_cached
        if self._subprocess_fn is not None:
            self._supports_output_schema_cached = True
            return True
        env = build_probe_env()
        try:
            probe = run_subprocess_bounded(
                [self.binary, "exec", "--help"],
                env=env,
                timeout_sec=5.0,
            )
            combined = f"{probe.stdout}\n{probe.stderr}"
            supported = "--output-schema" in combined
        except OSError:
            supported = False
        self._supports_output_schema_cached = supported
        return supported

    def _read_only_flags(self) -> tuple[list[str], RunnerCapabilities]:
        caps = self._probe_capabilities()
        if not caps.supports_readonly_review or not caps.review_flags:
            detail = caps.error or f"{self.binary!r} does not advertise read-only sandbox flags."
            reason_code = "binary_missing" if caps.binary is None else "runner_unavailable"
            raise RunnerUnavailableError(
                f"Read-only 0-Lessons evidence audit unavailable for {self.binary!r}: {detail}",
                reason_code=reason_code,
            )
        return list(caps.review_flags), caps

    def _run_subprocess(
        self,
        argv: list[str],
        *,
        stdin_text: str,
        cwd: Path,
        env: dict[str, str],
        timeout_sec: float,
        stop_event: threading.Event | None,
        label: str,
    ) -> str:
        effective_stop = combine_stop_events(self._stop_event, stop_event)
        executable = argv[0]
        if self._subprocess_fn is not None:
            if effective_stop is not None and effective_stop.is_set():
                raise RunnerExecutionError(f"{label} cancelled by stop_event")
            start = time.monotonic()
            try:
                proc = self._subprocess_fn(
                    argv,
                    cwd=cwd,
                    env=env,
                    input=stdin_text,
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                elapsed_ms = int((time.monotonic() - start) * 1000)
                partial = format_timeout_partial_output(exc.stdout, exc.stderr)
                raise RunnerTimeoutError(
                    redact_text(f"{label} timed out after {timeout_sec:.1f}s"),
                    timeout_sec=int(max(1, timeout_sec)),
                    elapsed_ms=elapsed_ms,
                    partial_output=redact_text(partial),
                ) from exc
            except (FileNotFoundError, PermissionError) as exc:
                raise classify_spawn_os_error(
                    exc, executable=executable, cwd=cwd, label=label
                ) from exc
            if proc.returncode != 0:
                self._raise_nonzero(
                    returncode=proc.returncode,
                    stdout=proc.stdout,
                    stderr=proc.stderr,
                    executable=executable,
                    cwd=cwd,
                    label=label,
                )
            return proc.stdout

        idle_timeout: float | None = (
            float(self.agent_idle_timeout_sec) if self.agent_idle_timeout_sec > 0 else None
        )
        try:
            bounded = run_subprocess_bounded(
                argv,
                cwd=cwd,
                env=env,
                timeout_sec=timeout_sec,
                idle_timeout_sec=idle_timeout,
                stop_event=effective_stop,
                stdin_text=stdin_text,
            )
        except (FileNotFoundError, PermissionError) as exc:
            raise classify_spawn_os_error(exc, executable=executable, cwd=cwd, label=label) from exc
        if bounded.timed_out:
            partial = format_timeout_partial_output(bounded.stdout, bounded.stderr)
            raise RunnerTimeoutError(
                redact_text(f"{label} timed out after {timeout_sec:.1f}s"),
                timeout_sec=int(max(1, timeout_sec)),
                elapsed_ms=bounded.duration_ms,
                partial_output=redact_text(partial),
                timeout_reason=bounded.timeout_reason or "ceiling",
                cancellation_confirmed=bounded.cancellation_confirmed,
            )
        if bounded.cancelled:
            raise RunnerExecutionError(f"{label} cancelled by stop_event")
        if bounded.returncode != 0:
            self._raise_nonzero(
                returncode=bounded.returncode,
                stdout=bounded.stdout,
                stderr=bounded.stderr,
                executable=executable,
                cwd=cwd,
                label=label,
            )
        return bounded.stdout

    @staticmethod
    def _raise_nonzero(
        *,
        returncode: int,
        stdout: str,
        stderr: str,
        executable: str,
        cwd: Path,
        label: str,
    ) -> None:
        raw_detail = redact_text(stderr.strip() or stdout.strip() or f"exit code {returncode}")
        if returncode in {126, 127} or is_executable_missing_or_unexecutable(executable):
            raise RunnerUnavailableError(
                format_runner_error_message(f"{label} binary missing/unexecutable: ", raw_detail),
                reason_code="binary_missing",
            )
        _ = cwd
        raise invocation_error(
            format_runner_error_message(f"{label} exited with code {returncode}: ", raw_detail),
            raw_detail=raw_detail,
        )

    def run_schema_pass(
        self,
        *,
        prompt: str,
        json_schema: str,
        openai_strict_schema: str,
        role_label: str,
        timeout_sec: float | None = None,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Run one isolated headless strict-JSON pass inside a fresh empty temp directory."""
        effective_timeout = (
            float(timeout_sec) if timeout_sec is not None else float(self.timeout_sec)
        )
        review_flags, caps = self._read_only_flags()

        # Run inside a fresh empty read-only temp directory (ZERO repo/lessons access!).
        with tempfile.TemporaryDirectory(prefix=f"fc-evidence-{role_label}-") as tmp_dir:
            isolated_cwd = Path(tmp_dir)
            if self.runner_kind == RunnerKind.CODEX:
                return self._run_codex_pass(
                    prompt=prompt,
                    openai_strict_schema=openai_strict_schema,
                    review_flags=review_flags,
                    caps=caps,
                    cwd=isolated_cwd,
                    timeout_sec=effective_timeout,
                    stop_event=stop_event,
                    role_label=role_label,
                )
            return self._run_agy_pass(
                prompt=prompt,
                json_schema=json_schema,
                review_flags=review_flags,
                cwd=isolated_cwd,
                timeout_sec=effective_timeout,
                stop_event=stop_event,
                role_label=role_label,
            )

    def _run_codex_pass(
        self,
        *,
        prompt: str,
        openai_strict_schema: str,
        review_flags: list[str],
        caps: RunnerCapabilities,
        cwd: Path,
        timeout_sec: float,
        stop_event: threading.Event | None,
        role_label: str,
    ) -> dict[str, Any]:
        from forgecruise.runners.codex import (
            CODEX_EXTRA_ENV_KEYS,
            _extract_codex_terminal_failure,
            _extract_codex_text,
        )

        schema_file: Path | None = None
        schema_flags: list[str] = []
        _ = caps
        try:
            if self._codex_supports_output_schema():
                fd, tmp_name = tempfile.mkstemp(prefix="fc-evidence-schema-", suffix=".json")
                schema_file = Path(tmp_name)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(openai_strict_schema)
                schema_flags = ["--output-schema", str(schema_file)]

            model_flags: list[str] = []
            if self.model:
                model_flags.extend(["-m", self.model])
            if self.effort is not None:
                model_flags.extend(["-c", f"model_reasoning_effort={self.effort.value}"])

            argv = [
                self.binary,
                "exec",
                "--json",
                "--skip-git-repo-check",
                *review_flags,
                *schema_flags,
                *model_flags,
                "--",
                "-",
            ]
            env = build_sanitized_env(extra_allow=set(CODEX_EXTRA_ENV_KEYS))
            stdout = self._run_subprocess(
                argv,
                stdin_text=prompt,
                cwd=cwd,
                env=env,
                timeout_sec=timeout_sec,
                stop_event=stop_event,
                label=f"codex {role_label}",
            )
        finally:
            if schema_file is not None:
                with suppress(OSError):
                    schema_file.unlink()

        terminal_failure = _extract_codex_terminal_failure(stdout)
        if terminal_failure is not None:
            err_code, err_detail, is_refusal = terminal_failure
            safe_detail = redact_text(err_detail)
            if is_refusal:
                raise RunnerPolicyRefusalError(
                    format_runner_error_message(f"codex {role_label} refused: ", safe_detail)
                )
            raise invocation_error(
                format_runner_error_message(f"codex {role_label} failed: ", safe_detail),
                code=err_code,
                raw_detail=safe_detail,
            )

        text = _extract_codex_text(stdout, final_only=True)
        return extract_final_json_object(text, error_label=f"{role_label} JSON report")

    def _run_agy_pass(
        self,
        *,
        prompt: str,
        json_schema: str,
        review_flags: list[str],
        cwd: Path,
        timeout_sec: float,
        stop_event: threading.Event | None,
        role_label: str,
    ) -> dict[str, Any]:
        from forgecruise.runners.antigravity import (
            AGY_EXTRA_ENV_KEYS,
            _encode_stream_json_prompt,
            _extract_agy_envelope,
            _extract_agy_terminal_error_event,
            _is_agy_print_timeout,
        )

        argv = [
            self.binary,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
            "--print-timeout",
            "0s",
        ]
        if self.model:
            argv.extend(["--model", self.model])
        if self.effort is not None:
            argv.extend(["--effort", self.effort.value])
        argv.extend([*review_flags, "--json-schema", json_schema])

        env = build_sanitized_env(extra_allow=set(AGY_EXTRA_ENV_KEYS))
        stdout = self._run_subprocess(
            argv,
            stdin_text=_encode_stream_json_prompt(prompt),
            cwd=cwd,
            env=env,
            timeout_sec=timeout_sec,
            stop_event=stop_event,
            label=f"agy {role_label}",
        )
        err_ev = _extract_agy_terminal_error_event(stdout)
        if err_ev is not None:
            msg = redact_text(str(err_ev.get("message") or err_ev.get("error") or "agy error"))
            raise RunnerExecutionError(f"agy {role_label} error: {bound_runner_diagnostic(msg)}")

        envelope = _extract_agy_envelope(stdout)
        if envelope is None:
            raise RunnerExecutionError(f"agy {role_label} did not emit terminal result envelope")

        status_val = str(envelope.get("status") or "").strip().upper()
        if status_val and status_val != "SUCCESS":
            raw_err = envelope.get("error")
            err_code: str | None = None
            err_msg = ""
            if isinstance(raw_err, dict):
                raw_code = raw_err.get("code") or raw_err.get("type") or raw_err.get("reason")
                if isinstance(raw_code, str) and raw_code.strip():
                    err_code = raw_code.strip()
                raw_msg = raw_err.get("message")
                if isinstance(raw_msg, str) and raw_msg.strip():
                    err_msg = raw_msg.strip()
            elif isinstance(raw_err, str) and raw_err.strip():
                err_msg = raw_err.strip()
            if err_code is None:
                raw_code = envelope.get("error_code") or envelope.get("code")
                if isinstance(raw_code, str) and raw_code.strip():
                    err_code = raw_code.strip()
            if not err_msg:
                raw_msg = envelope.get("message")
                if isinstance(raw_msg, str) and raw_msg.strip():
                    err_msg = raw_msg.strip()
            err_detail = redact_text(err_msg or f"Unknown Antigravity CLI {status_val} error")
            if _is_agy_print_timeout(err_detail, envelope):
                raise RunnerTimeoutError(
                    format_runner_error_message(f"agy {role_label} timed out: ", err_detail),
                    timeout_sec=int(max(1, timeout_sec)),
                    elapsed_ms=0,
                    partial_output="",
                )
            refusal_err = extract_provider_refusal_metadata(envelope, allow_error_fields=True)
            if refusal_err is not None:
                _ref_code, ref_msg = refusal_err
                raise RunnerPolicyRefusalError(
                    format_runner_error_message(
                        f"agy {role_label} returned {status_val} status: ",
                        redact_text(ref_msg),
                    )
                )
            raise invocation_error(
                format_runner_error_message(
                    f"agy {role_label} returned {status_val} status: ", err_detail
                ),
                code=err_code,
                raw_detail=err_detail,
            )

        if _is_agy_print_timeout("", envelope):
            raise RunnerTimeoutError(
                f"agy {role_label} timed out (print_timeout)",
                timeout_sec=int(max(1, timeout_sec)),
                elapsed_ms=0,
                partial_output="",
            )

        refusal = extract_provider_refusal_metadata(envelope, allow_error_fields=False)
        if refusal is not None:
            _ref_code, ref_msg = refusal
            raise RunnerPolicyRefusalError(
                format_runner_error_message(
                    f"agy {role_label} refused request: ",
                    redact_text(ref_msg),
                )
            )
        refusal = extract_provider_refusal_metadata(envelope, allow_error_fields=False)
        if refusal is not None:
            _code, ref_msg = refusal
            raise RunnerPolicyRefusalError(
                format_runner_error_message(f"agy {role_label} refused: ", redact_text(ref_msg))
            )
        structured = envelope.get("structured_output")
        if isinstance(structured, dict):
            return structured
        text = str(envelope.get("response") or "").strip() or stdout.strip()
        return extract_final_json_object(text, error_label=f"{role_label} JSON report")


def _worsen_finding(current: FindingLiteral, proposed: str) -> FindingLiteral:
    """Strictly monotonic downgrade-only combiner (NEVER upgrades deterministic vetoes)."""
    if proposed not in _FINDING_SEVERITY_RANK:
        return current
    if _FINDING_SEVERITY_RANK[proposed] > _FINDING_SEVERITY_RANK[current]:
        return proposed  # type: ignore[return-value]
    return current


def _admissible_actions_for_combined(
    finding: FindingLiteral,
    *,
    reusable_patch: bool,
    evidence_audit_complete: bool,
    promote_blocked_by_stage_two: bool,
) -> tuple[ActionLiteral, ...]:
    if finding == "invalid":
        return ("DROP", "DEFER")
    if finding in {"falsified", "inconclusive"}:
        return ("REWRITE", "DROP", "DEFER")
    if (
        finding == "supported"
        and reusable_patch
        and evidence_audit_complete
        and not promote_blocked_by_stage_two
    ):
        return ("PROMOTE", "REWRITE", "DROP", "DEFER")
    return ("REWRITE", "DROP", "DEFER")


def _redact_auditor_report(report: EvidenceAuditReport) -> EvidenceAuditReport:
    return report.model_copy(
        update={
            "summary": _redact_and_bound(report.summary, max_chars=2000),
            "claim_scope_assessment": _redact_and_bound(
                report.claim_scope_assessment, max_chars=1000
            ),
            "findings": [
                f.model_copy(
                    update={
                        "title": redact_text(f.title)[:240],
                        "detail": _redact_and_bound(f.detail, max_chars=2000),
                        "evidence_ref": redact_text(f.evidence_ref)[:240],
                    }
                )
                for f in report.findings
            ],
            "incomplete_reason": (
                _redact_and_bound(report.incomplete_reason, max_chars=500)
                if report.incomplete_reason
                else None
            ),
        }
    )


def _redact_skeptic_report(report: EvidenceSkepticReport) -> EvidenceSkepticReport:
    return report.model_copy(
        update={
            "summary": _redact_and_bound(report.summary, max_chars=2000),
            "challenges": [
                c.model_copy(
                    update={
                        "title": redact_text(c.title)[:240],
                        "detail": _redact_and_bound(c.detail, max_chars=2000),
                    }
                )
                for c in report.challenges
            ],
            "incomplete_reason": (
                _redact_and_bound(report.incomplete_reason, max_chars=500)
                if report.incomplete_reason
                else None
            ),
        }
    )


def run_evidence_audit_and_skeptic(
    *,
    request: ResearchRequest,
    spec: SpecContract,
    sealed_bundle: SealedArtifactBundle,
    deterministic_audit: ResearchAuditResult,
    auditor_adapter: EvidenceSchemaRunner,
    skeptic_adapter: EvidenceSchemaRunner | None = None,
    evaluation_plan: ReplayEvaluationPlan | None = None,
    discovery_claim: DiscoveryClaim | None = None,
    timeout_sec: float | None = None,
    stop_event: threading.Event | None = None,
) -> CombinedEvidenceAuditResult:
    """Execute 0-Lessons Evidence Auditor + independent Skeptic with deterministic veto precedence.

    Never upgrades deterministic `invalid`/`falsified`/`inconclusive` vetoes.
    Marks incomplete/failed/timed-out auditor or skeptic runs as `evidence_audit_complete=False`
    and blocks `PROMOTE` fail-closed.
    """
    from forgecruise.ade.orca import OrcaAgentRunner

    if isinstance(auditor_adapter, OrcaAgentRunner):
        raise EvidenceAuditConfigError(
            "OrcaAgentRunner cannot be used as the 0-Lessons Evidence Auditor."
        )
    effective_skeptic: EvidenceSchemaRunner = (
        skeptic_adapter if skeptic_adapter is not None else auditor_adapter
    )
    if isinstance(effective_skeptic, OrcaAgentRunner):
        raise EvidenceAuditConfigError(
            "OrcaAgentRunner cannot be used as the 0-Lessons Evidence Skeptic."
        )

    deadline = time.monotonic() + timeout_sec if timeout_sec is not None else None

    def remaining() -> float | None:
        if stop_event is not None and stop_event.is_set():
            raise RunnerExecutionError("Evidence review cancelled")
        if deadline is None:
            return None
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("Evidence review deadline expired")
        return left

    packet = compile_sealed_evidence_packet(
        request=request,
        spec=spec,
        sealed_bundle=sealed_bundle,
        deterministic_audit=deterministic_audit,
        evaluation_plan=evaluation_plan,
        discovery_claim=discovery_claim,
    )
    packet_sha = packet.compute_sha()
    det_finding: FindingLiteral = deterministic_audit.verdict.finding
    det_audit_sha = deterministic_audit.verdict.audit_sha
    incomplete_reasons: list[str] = []

    # Pass 1: 0-Lessons Evidence Auditor
    auditor_report: EvidenceAuditReport | None = None
    auditor_report_sha: str | None = None
    auditor_complete = False
    auditor_prompt = build_evidence_auditor_prompt(packet)
    try:
        raw_auditor = auditor_adapter.run_schema_pass(
            prompt=auditor_prompt,
            json_schema=EVIDENCE_AUDIT_JSON_SCHEMA,
            openai_strict_schema=CODEX_EVIDENCE_AUDIT_JSON_SCHEMA,
            role_label="evidence_auditor",
            timeout_sec=remaining(),
            stop_event=stop_event,
        )
        remaining()
        parsed_auditor = _redact_auditor_report(EvidenceAuditReport.model_validate(raw_auditor))
        auditor_report = parsed_auditor
        if parsed_auditor.status == "complete":
            auditor_complete = True
            auditor_report_sha = sha256_canonical_json(parsed_auditor, exclude_fields=())
        else:
            incomplete_reasons.append(
                "Evidence auditor reported incomplete status: "
                + (parsed_auditor.incomplete_reason or "unspecified")
            )
    except (
        RunnerExecutionError,
        RunnerTimeoutError,
        RunnerPolicyRefusalError,
        RunnerUnavailableError,
        ValidationError,
        ValueError,
        OSError,
    ) as exc:
        incomplete_reasons.append(
            f"Evidence auditor failed: {_redact_and_bound(str(exc), max_chars=400)}"
        )

    # Pass 2: Separate fresh-context 0-Lessons Evidence Skeptic
    skeptic_report: EvidenceSkepticReport | None = None
    skeptic_report_sha: str | None = None
    skeptic_complete = False
    if auditor_report is not None:
        skeptic_prompt = build_evidence_skeptic_prompt(packet, auditor_report)
        try:
            raw_skeptic = effective_skeptic.run_schema_pass(
                prompt=skeptic_prompt,
                json_schema=EVIDENCE_SKEPTIC_JSON_SCHEMA,
                openai_strict_schema=CODEX_EVIDENCE_SKEPTIC_JSON_SCHEMA,
                role_label="evidence_skeptic",
                timeout_sec=remaining(),
                stop_event=stop_event,
            )
            remaining()
            parsed_skeptic = _redact_skeptic_report(
                EvidenceSkepticReport.model_validate(raw_skeptic)
            )
            skeptic_report = parsed_skeptic
            if parsed_skeptic.status == "complete":
                skeptic_complete = True
                skeptic_report_sha = sha256_canonical_json(parsed_skeptic, exclude_fields=())
            else:
                incomplete_reasons.append(
                    "Evidence skeptic reported incomplete status: "
                    + (parsed_skeptic.incomplete_reason or "unspecified")
                )
        except (
            RunnerExecutionError,
            RunnerTimeoutError,
            RunnerPolicyRefusalError,
            RunnerUnavailableError,
            ValidationError,
            ValueError,
            OSError,
        ) as exc:
            incomplete_reasons.append(
                f"Evidence skeptic failed: {_redact_and_bound(str(exc), max_chars=400)}"
            )
    else:
        incomplete_reasons.append(
            "Evidence skeptic skipped because evidence auditor did not return a report."
        )

    evidence_audit_complete = bool(
        auditor_complete
        and skeptic_complete
        and auditor_report_sha is not None
        and skeptic_report_sha is not None
    )

    # Strict deterministic veto precedence: ONLY downgrade, NEVER upgrade!
    effective_finding: FindingLiteral = det_finding
    extra_integrity_errors: list[str] = list(deterministic_audit.integrity_errors)
    rationale_notes: list[str] = [redact_text(deterministic_audit.verdict.rationale)]

    if auditor_report is not None:
        effective_finding = _worsen_finding(effective_finding, auditor_report.verdict)
        blocking_findings = [
            f for f in auditor_report.findings if f.severity in {"blocker", "major"}
        ]
        if blocking_findings:
            for bf in blocking_findings:
                extra_integrity_errors.append(f"auditor[{bf.category}:{bf.severity}]: {bf.title}")
            if any(
                bf.category in {"leakage", "citation_error", "missing_scenario"}
                and bf.severity == "blocker"
                for bf in blocking_findings
            ):
                effective_finding = _worsen_finding(effective_finding, "invalid")
            elif effective_finding in {"supported", "framed"}:
                effective_finding = _worsen_finding(effective_finding, "inconclusive")
        rationale_notes.append(f"Auditor: {auditor_report.summary}")

    if skeptic_report is not None:
        if skeptic_report.recommended_downgrade != "none":
            effective_finding = _worsen_finding(
                effective_finding, skeptic_report.recommended_downgrade
            )
        sustained_blocking = [
            c
            for c in skeptic_report.challenges
            if c.sustained and c.severity in {"blocker", "major"}
        ]
        if sustained_blocking:
            for ch in sustained_blocking:
                extra_integrity_errors.append(f"skeptic[{ch.category}:{ch.severity}]: {ch.title}")
            if any(
                ch.category in {"leakage", "citation_error", "missing_scenario"}
                and ch.severity == "blocker"
                for ch in sustained_blocking
            ):
                effective_finding = _worsen_finding(effective_finding, "invalid")
            elif effective_finding in {"supported", "framed"}:
                effective_finding = _worsen_finding(effective_finding, "inconclusive")
        elif not skeptic_report.agrees_with_verdict and effective_finding in {
            "supported",
            "framed",
        }:
            effective_finding = _worsen_finding(effective_finding, "inconclusive")
        rationale_notes.append(f"Skeptic: {skeptic_report.summary}")

    if incomplete_reasons:
        rationale_notes.append(
            "Audit incomplete (PROMOTE blocked): " + "; ".join(incomplete_reasons)
        )

    effective_reusable_patch = bool(
        deterministic_audit.verdict.reusable_patch
        and effective_finding == "supported"
        and evidence_audit_complete
        and auditor_report is not None
        and auditor_report.verdict == "supported"
        and auditor_report.reusable_patch_recommended
        and skeptic_report is not None
        and skeptic_report.agrees_with_verdict
        and skeptic_report.recommended_downgrade == "none"
        and not deterministic_audit.promote_blocked_by_stage_two
    )

    admissible_actions = _admissible_actions_for_combined(
        effective_finding,
        reusable_patch=effective_reusable_patch,
        evidence_audit_complete=evidence_audit_complete,
        promote_blocked_by_stage_two=deterministic_audit.promote_blocked_by_stage_two,
    )

    # Fold deterministic audit + both 0-Lessons report hashes into final `audit_sha`.
    combined_audit_payload = {
        "schema_version": 2,
        "bundle_sha": sealed_bundle.bundle_sha,
        "packet_sha": packet_sha,
        "deterministic_audit_sha": det_audit_sha,
        "auditor_report_sha": auditor_report_sha,
        "skeptic_report_sha": skeptic_report_sha,
        "evidence_audit_complete": evidence_audit_complete,
        "finding": effective_finding,
        "reusable_patch": effective_reusable_patch,
        "promote_blocked_by_stage_two": deterministic_audit.promote_blocked_by_stage_two,
    }
    combined_audit_sha = sha256_canonical_json(combined_audit_payload, exclude_fields=())
    combined_rationale = _redact_and_bound(" | ".join(rationale_notes), max_chars=4096)
    final_verdict = ResearchVerdict(
        bundle_sha=sealed_bundle.bundle_sha,
        audit_sha=combined_audit_sha,
        finding=effective_finding,
        rationale=combined_rationale,
        reusable_patch=effective_reusable_patch,
    )

    return CombinedEvidenceAuditResult(
        verdict=final_verdict,
        admissible_actions=admissible_actions,
        deterministic_audit_sha=det_audit_sha,
        packet_sha=packet_sha,
        auditor_report=auditor_report,
        skeptic_report=skeptic_report,
        auditor_report_sha=auditor_report_sha,
        skeptic_report_sha=skeptic_report_sha,
        evidence_audit_complete=evidence_audit_complete,
        incomplete_reasons=tuple(incomplete_reasons),
        integrity_errors=tuple(extra_integrity_errors),
        finalist_patch_sha=sealed_bundle.bundle.finalist_patch_sha,
        promote_blocked_by_stage_two=deterministic_audit.promote_blocked_by_stage_two,
        audited_at=utc_now_iso(),
    )


def resolve_evidence_audit_adapters(
    *,
    review_runner: Any,
    skeptic_verifier_runner: Any | None = None,
    auditor_adapter: EvidenceSchemaRunner | None = None,
    skeptic_adapter: EvidenceSchemaRunner | None = None,
) -> tuple[EvidenceSchemaRunner, EvidenceSchemaRunner]:
    """Resolve dedicated 0-Lessons Auditor and Skeptic adapters, strictly rejecting Orca."""
    resolved_auditor = (
        auditor_adapter
        if auditor_adapter is not None
        else HeadlessEvidenceSchemaAdapter.from_agent_runner(review_runner)
    )
    if skeptic_adapter is not None:
        resolved_skeptic = skeptic_adapter
    elif skeptic_verifier_runner is not None:
        resolved_skeptic = HeadlessEvidenceSchemaAdapter.from_agent_runner(skeptic_verifier_runner)
    else:
        resolved_skeptic = resolved_auditor
    return resolved_auditor, resolved_skeptic


__all__ = [
    "CODEX_EVIDENCE_AUDIT_JSON_SCHEMA",
    "CODEX_EVIDENCE_SKEPTIC_JSON_SCHEMA",
    "EVIDENCE_AUDIT_JSON_SCHEMA",
    "EVIDENCE_SKEPTIC_JSON_SCHEMA",
    "MAX_EVIDENCE_BLOB_READ_BYTES",
    "MAX_EVIDENCE_DIFF_EXCERPT_CHARS",
    "MAX_EVIDENCE_REPORT_EXCERPT_CHARS",
    "CombinedEvidenceAuditResult",
    "EvidenceAuditConfigError",
    "EvidenceAuditFinding",
    "EvidenceAuditReport",
    "EvidencePacket",
    "EvidenceSchemaRunner",
    "EvidenceSkepticChallenge",
    "EvidenceSkepticReport",
    "HeadlessEvidenceSchemaAdapter",
    "MockEvidenceSchemaAdapter",
    "build_evidence_auditor_prompt",
    "build_evidence_skeptic_prompt",
    "compile_sealed_evidence_packet",
    "resolve_evidence_audit_adapters",
    "run_evidence_audit_and_skeptic",
]
