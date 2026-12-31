"""Dedicated research-lane coordinator, crash recovery, and alternate-path guards."""

from __future__ import annotations

import contextlib
import inspect
import json
import threading
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from forgecruise.config import ResearchPolicyConfig, authorize_control_actor
from forgecruise.models import (
    ControlIntentKind,
    NeedsHumanGate,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecKind,
    SpecStatus,
    StepKind,
    StepOutcomeCode,
    StepStatus,
    compute_spec_sha,
)
from forgecruise.ports import ResearchBackend, ResearchLookupUncertainError, VerifyExecutor
from forgecruise.projections import parse_iso_utc, redact_text
from forgecruise.research.adapters import (
    create_registered_research_adapter,
    extract_discovery_claim_from_bundle,
)
from forgecruise.research.audit import (
    DiscoveryClaim,
    ReplayEvaluationPlan,
    ReplayScorer,
    ResearchAuditInfraError,
    ResearchAuditResult,
    audit_research_bundle,
)
from forgecruise.research.budget import (
    BudgetUsage,
    ResearchBudgetAllocator,
    ResearchBudgetError,
    replay_allocation_id_for,
    resolve_deadline_bounded_timeouts,
    search_allocation_id_for,
)
from forgecruise.research.closeout import (
    ResearchCloseoutError,
    ResearchDecisionPreview,
    ResearchDecisionResult,
    ResearchDocsContext,
    decide_research_spec,
    preview_research_decision,
    recover_pending_research_outbox,
    show_research_status,
)
from forgecruise.research.evidence_auditor import (
    EvidenceAuditConfigError,
    EvidenceSchemaRunner,
    resolve_evidence_audit_adapters,
    run_evidence_audit_and_skeptic,
)
from forgecruise.research.exchange import (
    DEFAULT_MAX_JSON_BYTES,
    ExchangeError,
    ExchangeQuotaExceededError,
    ExchangeValidationError,
    SealedArtifactBundle,
    SealedFileRecord,
    StagedExchangePaths,
    _assert_no_symlink_ancestors,
    _open_regular_file_nofollow_bounded,
    compute_event_seq_hash,
    compute_input_manifest_sha,
    compute_tree_manifest_sha,
    parse_untrusted_json_file,
    stage_research_exchange,
)
from forgecruise.research.models import (
    DiscoveryTask,
    ExperimentTrial,
    FeasibilityTask,
    OptimizationTask,
    ResearchContract,
    ResearchJob,
    ResearchProgress,
    ResearchRequest,
    compute_research_bundle_sha,
    compute_research_policy_sha,
    compute_research_request_sha,
)
from forgecruise.research.process import (
    ResearchBackendError,
    ResearchCancelError,
)
from forgecruise.research.seed import ResearchSeedError, persist_verified_seed_blob
from forgecruise.store import DEFAULT_RUN_LEASE_TTL_SEC, ResearchAttemptRecord
from forgecruise.verify_executors import (
    ReplayIsolationError,
    VerifyExecutionRequest,
    qualify_research_replay_executor,
)
from forgecruise.workspace import BoundedSubprocessResult, GitWorktreeSandbox, WorkspaceError

if TYPE_CHECKING:
    from forgecruise.engine._runtime import EngineRuntime

ResearchPathsContext = ResearchDocsContext

ResearchBackendFactory = Callable[[str], ResearchBackend]
EvaluationPlanResolver = Callable[[SpecContract], ReplayEvaluationPlan | None]
DiscoveryClaimResolver = Callable[[SpecContract, SealedArtifactBundle], DiscoveryClaim | None]

_POLL_INTERVAL_SEC = 0.05
_LEASE_RENEW_INTERVAL_SEC = 60.0


@dataclass(frozen=True)
class ResearchCancelResult:
    """Confirmed cancellation outcome bound to `(attempt_id, epoch)`."""

    spec_id: str
    run_id: str
    attempt_id: str
    epoch: int
    substate: str
    run_phase: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "spec_id": self.spec_id,
            "run_id": self.run_id,
            "attempt_id": self.attempt_id,
            "epoch": self.epoch,
            "substate": self.substate,
            "run_phase": self.run_phase,
            "reason": self.reason,
        }


def is_research_spike(spec: SpecContract) -> bool:
    """Return True iff `spec` is an opt-in research-enabled SPIKE."""
    return spec.kind == SpecKind.SPIKE and isinstance(spec.research, ResearchContract)


def is_spec_research_managed(
    runtime: EngineRuntime,
    spec_id: str,
    spec: SpecContract | None = None,
) -> bool:
    """Guard by BOTH current YAML `spec.research` AND durable `research_attempts` rows."""
    if spec is not None and isinstance(spec.research, ResearchContract):
        return True
    return runtime.store.has_research_attempts(spec_id, project_id=runtime.project_id)


def _call_backend_lookup(
    backend: ResearchBackend,
    attempt_id: str,
    *,
    request_sha: str | None = None,
    epoch: int | None = None,
) -> ResearchJob | None:
    """Call `backend.lookup` passing `epoch` when supported by the adapter signature."""
    sig = inspect.signature(backend.lookup)
    kwargs: dict[str, Any] = {}
    if "request_sha" in sig.parameters:
        kwargs["request_sha"] = request_sha
    if "epoch" in sig.parameters and epoch is not None:
        kwargs["epoch"] = epoch
    return backend.lookup(attempt_id, **kwargs)


def _has_active_attempt_lease(attempt: ResearchAttemptRecord, *, now_dt: datetime) -> bool:
    if not attempt.lease_until:
        return False
    expiry = parse_iso_utc(attempt.lease_until)
    return expiry is not None and expiry > now_dt


def _build_program_markdown(spec: SpecContract) -> str:
    contract = spec.research
    assert contract is not None
    lines = [
        f"# Research Program: {spec.id} — {spec.title}",
        "",
        f"Question: {contract.question}",
        f"Backend: {contract.backend}",
        "",
    ]
    task = contract.task
    if isinstance(task, FeasibilityTask):
        lines.extend(
            [
                f"Baseline (H0): {task.baseline_h0}",
                f"Intervention (H1): {task.intervention_h1}",
                f"Falsifier: {task.falsifier}",
            ]
        )
    elif isinstance(task, OptimizationTask):
        lines.extend(
            [
                f"Metric: {task.metric_name} ({task.direction}, "
                f"unit={task.unit}, min_effect={task.min_effect})",
            ]
        )
    elif isinstance(task, DiscoveryTask):
        lines.extend([f"Decision Blocked: {task.decision_blocked}"])
    lines.extend(["", "## Spec Body", spec.body_markdown.strip()])
    return "\n".join(lines).rstrip() + "\n"


def _build_public_plan(
    spec: SpecContract,
    evaluation_plan: ReplayEvaluationPlan | None,
) -> dict[str, Any]:
    """Build candidate-visible public plan strictly containing opaque commitments only."""
    contract = spec.research
    assert contract is not None
    task = contract.task
    if isinstance(task, DiscoveryTask):
        return {
            "mode": "A",
            "source_set_sha": task.source_set_sha,
            "rubric_sha": task.rubric_sha,
        }
    plan_info: dict[str, Any] = {
        "mode": task.mode,
        "evaluation_plan_sha": task.evaluation_plan_sha,
    }
    if evaluation_plan is not None:
        plan_info["plan_id"] = evaluation_plan.plan_id
        plan_info["metric_name"] = evaluation_plan.metric_name
        plan_info["unit"] = evaluation_plan.unit
        plan_info["direction"] = evaluation_plan.direction
        plan_info["scenario_ids"] = [s.scenario_id for s in evaluation_plan.scenarios]
    return plan_info


def _serialize_audit_verdict_payload(audit_res: ResearchAuditResult) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "bundle_sha": audit_res.verdict.bundle_sha,
        "audit_sha": audit_res.verdict.audit_sha,
        "finding": audit_res.verdict.finding,
        "rationale": redact_text(audit_res.verdict.rationale),
        "reusable_patch": audit_res.verdict.reusable_patch,
        "admissible_actions": list(audit_res.admissible_actions),
        "integrity_errors": [redact_text(e) for e in audit_res.integrity_errors],
        "promote_blocked_by_stage_two": audit_res.promote_blocked_by_stage_two,
    }
    if audit_res.metric_summary is not None:
        ms = audit_res.metric_summary
        payload["metric_summary"] = {
            "metric_name": ms.metric_name,
            "unit": ms.unit,
            "direction": ms.direction,
            "baseline_mean": ms.baseline_mean,
            "candidate_mean": ms.candidate_mean,
            "effect": ms.effect,
            "ci_low": ms.ci_low,
            "ci_high": ms.ci_high,
            "baseline_invocations": ms.baseline_invocations,
            "candidate_invocations": ms.candidate_invocations,
            "critical_slice_regressions": list(ms.critical_slice_regressions),
            "falsifiers_triggered": list(ms.falsifiers_triggered),
        }
    return payload


class _DeadlineBoundedReplayExecutor:
    """Dynamically bounds every replay invocation to `attempt.deadline_at` and idle watchdog."""

    def __init__(
        self,
        inner: VerifyExecutor,
        *,
        deadline_at: str,
        idle_timeout_sec: float | None = None,
    ) -> None:
        self._inner = inner
        self._deadline_at = deadline_at
        self._idle_timeout_sec = idle_timeout_sec

    @property
    def mode(self) -> Any:
        return self._inner.mode

    @property
    def config(self) -> Any:
        return getattr(self._inner, "config", None)

    @property
    def requires_clean_detached_checkout(self) -> bool:
        return self._inner.requires_clean_detached_checkout

    def execute(self, request: VerifyExecutionRequest) -> BoundedSubprocessResult:
        try:
            bounded = resolve_deadline_bounded_timeouts(
                self._deadline_at,
                requested_timeout_sec=request.timeout_sec,
                idle_timeout_sec=self._idle_timeout_sec,
            )
        except ResearchBudgetError as exc:
            raise ResearchAuditInfraError(
                f"Research absolute deadline expired during confirmation replay: {exc}"
            ) from exc
        bounded_req = replace(
            request,
            timeout_sec=bounded.timeout_sec,
            deadline_monotonic=time.monotonic() + bounded.timeout_sec,
            idle_timeout_sec=bounded.idle_timeout_sec,
        )
        return self._inner.execute(bounded_req)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class ResearchLaneCoordinator:
    """Routes opt-in research SPIKEs through reservation-first budget, sandbox, audit & closeout."""

    def __init__(
        self,
        runtime: EngineRuntime,
        *,
        paths: ResearchPathsContext | None = None,
        backends: Mapping[str, ResearchBackend] | None = None,
        backend_factory: ResearchBackendFactory | None = None,
        evaluation_plans: Mapping[str, ReplayEvaluationPlan] | None = None,
        evaluation_plan_resolver: EvaluationPlanResolver | None = None,
        verify_executor: VerifyExecutor | None = None,
        replay_scorer: ReplayScorer | None = None,
        discovery_claim_resolver: DiscoveryClaimResolver | None = None,
        evidence_auditor_adapter: EvidenceSchemaRunner | None = None,
        evidence_skeptic_adapter: EvidenceSchemaRunner | None = None,
        poll_interval_sec: float = _POLL_INTERVAL_SEC,
    ) -> None:
        self.runtime = runtime
        self.paths = paths
        self._backends: dict[str, ResearchBackend] = dict(backends or {})
        self._backend_factory = backend_factory
        self._evaluation_plans: dict[str, ReplayEvaluationPlan] = {
            k.strip().upper(): v for k, v in (evaluation_plans or {}).items()
        }
        self._evaluation_plan_resolver = evaluation_plan_resolver
        self._verify_executor = verify_executor
        self._replay_scorer = replay_scorer
        self._discovery_claim_resolver = discovery_claim_resolver
        self._evidence_auditor_adapter = evidence_auditor_adapter
        self._evidence_skeptic_adapter = evidence_skeptic_adapter
        self._poll_interval_sec = max(0.01, float(poll_interval_sec))
        # Serialize launch intent through spawn with operator cancellation.
        self._launch_lock = threading.Lock()
        self._active_audits: dict[str, tuple[threading.Event, threading.Event]] = {}
        self._requests_by_attempt: dict[str, ResearchRequest] = {}
        self._exchanges_by_attempt: dict[str, StagedExchangePaths] = {}

    @property
    def policy(self) -> ResearchPolicyConfig:
        return self.runtime.config.research_policy

    def _state_dir(self) -> Path:
        if self.paths is not None:
            return self.paths.state_dir
        return self.runtime.store.db_path.parent

    def _require_docs_context(self) -> ResearchDocsContext:
        if self.paths is not None:
            return self.paths
        raise ResearchCloseoutError(
            "ResearchPathsContext is not configured on WorkflowEngine (zero cwd fallback); "
            "wire ResearchPathsContext from factory.py or pass research_paths explicitly."
        )

    def _allocator(self, attempt: ResearchAttemptRecord | None = None) -> ResearchBudgetAllocator:
        return ResearchBudgetAllocator(
            self.runtime.store,
            self.policy,
            project_id=self.runtime.project_id,
            lease_generation=attempt.lease_generation if attempt else 0,
        )

    def _resolve_evaluation_plan(self, spec: SpecContract) -> ReplayEvaluationPlan | None:
        if spec.id in self._evaluation_plans:
            return self._evaluation_plans[spec.id]
        if self._evaluation_plan_resolver is not None:
            return self._evaluation_plan_resolver(spec)
        return None

    def _resolve_verify_executor(self) -> VerifyExecutor | None:
        if self._verify_executor is not None:
            return self._verify_executor
        return getattr(self.runtime.sandbox, "verify_executor", None)

    def _resolve_backend(
        self,
        backend_name: str,
        *,
        for_dispatch: bool = False,
    ) -> ResearchBackend:
        if backend_name in self._backends:
            return self._backends[backend_name]
        if self._backend_factory is not None:
            try:
                adapter = self._backend_factory(backend_name)
                self._backends[backend_name] = adapter
                return adapter
            except ReplayIsolationError:
                if for_dispatch:
                    raise
                # Non-dispatch recovery/cancel must still reach live backend jobs even if
                # verify_executor configuration changed after launch.
                adapter = create_registered_research_adapter(
                    backend_name=backend_name,
                    policy=self.policy,
                    state_root=self._state_dir() / "research" / "adapters",
                    docker_bin=self.runtime.config.verify_executor.docker_bin,
                    store=self.runtime.store,
                    verify_executor=None,
                )
                return adapter
        adapter = create_registered_research_adapter(
            backend_name=backend_name,
            policy=self.policy,
            state_root=self._state_dir() / "research" / "adapters",
            docker_bin=self.runtime.config.verify_executor.docker_bin,
            store=self.runtime.store,
            verify_executor=self._resolve_verify_executor() if for_dispatch else None,
        )
        if for_dispatch:
            self._backends[backend_name] = adapter
        return adapter

    def _replay_pairs_for(
        self, spec: SpecContract, evaluation_plan: ReplayEvaluationPlan | None
    ) -> int:
        if spec.research is None:
            return 0
        if isinstance(spec.research.task, DiscoveryTask):
            return 0
        if evaluation_plan is not None and evaluation_plan.scenarios:
            return sum(max(1, len(s.seeds)) for s in evaluation_plan.scenarios)
        return 1

    # ------------------------------------------------------------------
    # Planning & Claiming
    # ------------------------------------------------------------------

    def _dependencies_merged(
        self,
        spec: SpecContract,
        *,
        specs_by_id: Mapping[str, SpecContract] | None = None,
    ) -> bool:
        if not spec.depends_on:
            return True
        if specs_by_id is not None:
            return self.runtime.are_dependencies_merged(spec, dict(specs_by_id))
        all_specs = self.runtime.spec_store.list_specs(include_archived=True)
        return self.runtime.are_dependencies_merged(spec, {s.id: s for s in all_specs})

    def _is_blocked_by_prior_attempt(self, spec: SpecContract) -> bool:
        active_att = self.runtime.store.get_active_research_attempt(
            self.runtime.project_id, spec.id
        )
        if active_att is not None:
            return True
        latest_att = self.runtime.store.get_latest_research_attempt(
            spec.id, project_id=self.runtime.project_id
        )
        if latest_att is None:
            return False
        if latest_att.substate not in {"failed", "cancelled"}:
            return True
        return latest_att.substate == "cancelled" and latest_att.spec_sha == compute_spec_sha(spec)

    def can_plan_research(
        self,
        spec: SpecContract,
        *,
        latest: RunRecord | None,
        specs_by_id: Mapping[str, SpecContract] | None = None,
    ) -> bool:
        """Return True iff `spec` is an eligible opt-in research SPIKE ready to launch."""
        if not is_research_spike(spec) or spec.is_promotion:
            return False
        if not self.policy.enabled:
            return False
        if spec.archived or spec.status != SpecStatus.READY:
            return False
        if spec.spec_review and not spec.spec_approved:
            return False
        if self.runtime.branch_policy_error(spec) is not None:
            return False
        if not self._dependencies_merged(spec, specs_by_id=specs_by_id):
            return False
        # Honor FEAT-079 `hold` before launching!
        controls = self.runtime.store.get_spec_controls(spec.id)
        if controls.held or self.runtime.store.has_pending_control_intent(
            spec.id, (ControlIntentKind.HOLD,)
        ):
            return False
        if latest is not None and (
            latest.phase.is_transient
            or latest.phase in {RunPhase.NEEDS_HUMAN, RunPhase.MERGED, RunPhase.RESEARCH_CLOSED}
        ):
            return False
        return not self._is_blocked_by_prior_attempt(spec)

    def claim_research_spec(
        self,
        spec: SpecContract,
        *,
        stop_event: threading.Event | None = None,
    ) -> tuple[RunRecord, list[Any]] | None:
        """Atomically reserve search+replay budget and claim a staging research attempt."""
        _ = stop_event
        if not is_research_spike(spec) or spec.is_promotion:
            return None
        if not self.policy.enabled:
            return None
        if spec.archived or spec.status != SpecStatus.READY:
            return None
        if spec.spec_review and not spec.spec_approved:
            return None
        if self.runtime.branch_policy_error(spec) is not None:
            return None
        if not self._dependencies_merged(spec):
            return None
        controls = self.runtime.store.get_spec_controls(spec.id)
        if controls.held or self.runtime.store.has_pending_control_intent(
            spec.id, (ControlIntentKind.HOLD,)
        ):
            return None
        latest_run = self.runtime.store.get_latest_run_for_spec(spec.id)
        if latest_run is not None and (
            latest_run.phase.is_transient
            or latest_run.phase in {RunPhase.NEEDS_HUMAN, RunPhase.MERGED, RunPhase.RESEARCH_CLOSED}
        ):
            return None
        if self._is_blocked_by_prior_attempt(spec):
            return None
        contract = spec.research
        assert contract is not None
        eval_plan = self._resolve_evaluation_plan(spec)
        base_oid = self.runtime.resolve_target_branch_sha(spec.target_branch)
        allocator = self._allocator()
        try:
            reserved = allocator.reserve_attempt(
                spec_id=spec.id,
                spec_sha=compute_spec_sha(spec),
                base_oid=base_oid,
                policy_sha=contract.policy_sha,
                backend=contract.backend,
                contract_budget=contract.budget,
                branch_name=f"fc/research-{spec.id}-{spec.slug}",
                target_branch=spec.target_branch,
                executor_host=self.runtime.config.resolved_host_id(),
                replay_pairs=self._replay_pairs_for(spec, eval_plan),
            )
        except ResearchBudgetError:
            return None
        if reserved is None:
            return None
        run, attempt, _budget_res = reserved
        self.runtime.sync_specs()
        self.runtime.store.append_event(
            "run.started",
            f"Started research run {run.id} ({attempt.attempt_id}) for {spec.id}.",
            spec_id=spec.id,
            run_id=run.id,
            payload={
                "project_id": self.runtime.project_id,
                "owner": redact_text(spec.owner) if spec.owner else None,
                "spec_id": spec.id,
                "run_id": run.id,
                "attempt_id": attempt.attempt_id,
                "epoch": attempt.epoch,
                "backend": contract.backend,
                "research": True,
            },
        )
        return run, []

    # ------------------------------------------------------------------
    # Execution: Staging -> Prelaunch -> Executing -> Collect -> Audit
    # ------------------------------------------------------------------

    def _build_and_stage_request(
        self,
        spec: SpecContract,
        attempt: ResearchAttemptRecord,
        *,
        search_budget: Any,
        evaluation_plan: ReplayEvaluationPlan | None,
    ) -> tuple[ResearchRequest, StagedExchangePaths, str]:
        contract = spec.research
        assert contract is not None
        program_md = _build_program_markdown(spec)
        public_plan = _build_public_plan(spec, evaluation_plan)

        exchange_root = self._state_dir() / "research" / "exchanges" / attempt.attempt_id
        # Stage once with a placeholder request to obtain deterministic snapshot_sha/input_manifest,
        # then write final canonical ResearchRequest with exact `input_manifest_sha`.
        placeholder_sha = "0" * 64
        plan_commitments: dict[str, str] = {}
        if isinstance(contract.task, (OptimizationTask, FeasibilityTask)):
            plan_commitments["evaluation_plan_sha"] = contract.task.evaluation_plan_sha
        elif isinstance(contract.task, DiscoveryTask):
            plan_commitments["source_set_sha"] = contract.task.source_set_sha
            plan_commitments["rubric_sha"] = contract.task.rubric_sha

        binding = self.policy.backend_bindings.get(contract.backend)
        backend_identity: dict[str, str] = {"backend": contract.backend}
        if binding is not None:
            backend_identity["isolation_mode"] = binding.isolation_mode.value
            if binding.image_digest:
                backend_identity["image_digest"] = binding.image_digest

        tmp_req = ResearchRequest(
            project_id=attempt.project_id,
            spec_id=spec.id,
            run_id=attempt.run_id,
            attempt_id=attempt.attempt_id,
            epoch=attempt.epoch,
            spec_sha=attempt.spec_sha,
            base_oid=attempt.base_oid,
            input_manifest_sha=placeholder_sha,
            effective_budget=search_budget,
            contract=contract,
            backend_identity=backend_identity,
            plan_commitments=plan_commitments,
        )
        first_stage = stage_research_exchange(
            exchange_root,
            request=tmp_req,
            repo_root=self.runtime.repo_root,
            program_md=program_md,
            public_plan=public_plan,
            submodules=self.runtime.config.submodules,
            submodule_mirrors=self.runtime.config.submodule_mirrors,
            git_bin=getattr(self.runtime.sandbox, "git_bin", "git"),
            verify_input_manifest=False,
        )
        final_input_sha = compute_input_manifest_sha(
            snapshot_sha=first_stage.snapshot_sha,
            program_md=program_md,
            public_plan=public_plan,
        )
        final_req = tmp_req.model_copy(update={"input_manifest_sha": final_input_sha})
        staged = stage_research_exchange(
            exchange_root,
            request=final_req,
            repo_root=self.runtime.repo_root,
            program_md=program_md,
            public_plan=public_plan,
            submodules=self.runtime.config.submodules,
            submodule_mirrors=self.runtime.config.submodule_mirrors,
            git_bin=getattr(self.runtime.sandbox, "git_bin", "git"),
            verify_input_manifest=True,
        )
        req_sha = compute_research_request_sha(final_req)
        self._requests_by_attempt[attempt.attempt_id] = final_req
        self._exchanges_by_attempt[attempt.attempt_id] = staged
        return final_req, staged, req_sha

    def _drain_backend_events(
        self,
        backend: ResearchBackend,
        spec: SpecContract,
        attempt: ResearchAttemptRecord,
        job_handle: str,
    ) -> int:
        last_seq = attempt.last_seq
        events = backend.events(job_handle, after_seq=last_seq)
        for ev in events:
            if ev.seq <= attempt.last_seq and not isinstance(ev, ExperimentTrial):
                continue
            if isinstance(ev, ExperimentTrial):
                seq_hash = compute_event_seq_hash(ev)
                self.runtime.store.record_research_trial(
                    lease_generation=attempt.lease_generation,
                    attempt_id=attempt.attempt_id,
                    project_id=attempt.project_id,
                    spec_id=spec.id,
                    run_id=attempt.run_id,
                    trial=ev,
                    seq_hash=seq_hash,
                    owner=spec.owner,
                )
                last_seq = max(last_seq, ev.seq)
            elif isinstance(ev, ResearchProgress):
                self.runtime.store.update_research_attempt(
                    attempt.attempt_id,
                    attempt.epoch,
                    lease_generation=attempt.lease_generation,
                    last_seq=ev.seq,
                )
                last_seq = max(last_seq, ev.seq)
        return last_seq

    def _stream_trials(
        self,
        backend: ResearchBackend,
        spec: SpecContract,
        attempt: ResearchAttemptRecord,
        job: ResearchJob,
    ) -> RunRecord | None:
        try:
            self._drain_backend_events(backend, spec, attempt, job.job_handle)
        except (ValueError, ExchangeValidationError, ExchangeQuotaExceededError) as exc:
            allocator = self._allocator(attempt)
            if job.state in {"running", "launching"}:
                try:
                    stopped = backend.cancel(
                        job.job_handle, reason="Research trial integrity conflict"
                    )
                    if stopped.state not in {"failed", "cancelled", "succeeded"}:
                        raise ResearchCancelError("Trial conflict cancellation unconfirmed")
                except (ResearchBackendError, ResearchLookupUncertainError) as cancel_error:
                    allocator.retain_unknown(
                        attempt.attempt_id, settlement_id="unknown:trial_conflict"
                    )
                    return self._pause_infra_aborted(
                        spec=spec,
                        attempt=attempt,
                        reason=str(cancel_error),
                        outcome="lookup_uncertain",
                        new_substate=None,
                    )
            allocator.settle_all_for_attempt(
                attempt.attempt_id,
                search_usage=BudgetUsage(
                    wall_seconds=allocator.elapsed_wall_seconds(attempt),
                    parallelism=1,
                    source="supervisor",
                ),
                settlement_suffix="trial_conflict",
            )
            return self._pause_infra_aborted(
                spec=spec,
                attempt=attempt,
                reason=f"Research trial integrity conflict for {spec.id}: {exc}",
            )
        except (ExchangeError, ResearchBackendError):
            # Only transient transport errors can defer to final sealing.
            return None
        return None

    def _collect_and_audit(
        self,
        *,
        spec: SpecContract,
        attempt: ResearchAttemptRecord,
        backend: ResearchBackend,
        job_handle: str,
        request: ResearchRequest,
        staged: StagedExchangePaths | None,
        allow_reaudit_pending: bool = False,
        stop_event: threading.Event | None = None,
    ) -> RunRecord:
        stop = stop_event or threading.Event()
        done = threading.Event()
        with self._launch_lock:
            if attempt.attempt_id in self._active_audits:
                raise ResearchAuditInfraError("Attempt already being audited")
            self._active_audits[attempt.attempt_id] = (stop, done)
        try:
            return self._audit_accounted(
                spec, attempt, backend, job_handle, request, staged, allow_reaudit_pending, stop
            )
        finally:
            done.set()
            with self._launch_lock:
                self._active_audits.pop(attempt.attempt_id, None)

    def _audit_accounted(
        self,
        spec: SpecContract,
        attempt: ResearchAttemptRecord,
        backend: ResearchBackend,
        job_handle: str,
        request: ResearchRequest,
        staged: StagedExchangePaths | None,
        allow_reaudit_pending: bool,
        stop_event: threading.Event,
    ) -> RunRecord:
        # Fence against concurrent cancellation before collection/audit.
        live_att = self.runtime.store.get_research_attempt(attempt.attempt_id)
        if (
            live_att is None
            or live_att.lease_generation != attempt.lease_generation
            or live_att.substate == "cancelled"
        ):
            cancelled_run = self.runtime.store.get_run(attempt.run_id)
            assert cancelled_run is not None
            return cancelled_run

        expected_subs: tuple[str, ...] = (
            ("launching", "executing", "collecting", "auditing", "awaiting_decision")
            if allow_reaudit_pending
            else ("launching", "executing", "collecting", "auditing")
        )
        collecting_att = self.runtime.store.update_research_attempt(
            attempt.attempt_id,
            attempt.epoch,
            lease_generation=attempt.lease_generation,
            substate="collecting",
            expected_substates=expected_subs,
        )
        if collecting_att is None:
            latest_run = self.runtime.store.get_run(attempt.run_id)
            assert latest_run is not None
            return latest_run
        attempt = collecting_att
        allocator = self._allocator(attempt)
        t_audit_start = time.monotonic()
        if not allow_reaudit_pending and any(
            row["phase"] == "replay" and row["entry_kind"] in {"settle", "release"}
            for row in self.runtime.store.list_research_budget_entries(attempt.attempt_id)
        ):
            # Recovery after a crash between failed replay settlement and its pause.
            return self._pause_infra_aborted(
                spec=spec, attempt=attempt, reason="Replay reservation already closed."
            )

        try:
            if request.spec_sha != attempt.spec_sha or compute_spec_sha(spec) != attempt.spec_sha:
                raise ValueError("Research Spec changed since approval")
            collect_sealed_fn = getattr(backend, "collect_sealed", None)
            if callable(collect_sealed_fn):
                sealed = collect_sealed_fn(job_handle)
            else:
                bundle = backend.collect(job_handle)
                bundle_sha = compute_research_bundle_sha(bundle)
                # Build a minimal sealed wrapper for injected test backends.
                from forgecruise.research.exchange import EventsReadResult

                seq_hashes = {t.seq: compute_event_seq_hash(t) for t in bundle.trials}
                highest_seq = max(seq_hashes, default=bundle.final_seq)
                files_map: dict[str, SealedFileRecord] = {}
                for art in bundle.files:
                    files_map[art.path] = SealedFileRecord(
                        rel_path=art.path,
                        stored_path=self._state_dir() / art.path,
                        sha256=art.sha256,
                        size_bytes=art.size_bytes,
                    )
                if "events.jsonl" not in files_map:
                    files_map["events.jsonl"] = SealedFileRecord(
                        rel_path="events.jsonl",
                        stored_path=self._state_dir() / "events.jsonl",
                        sha256=bundle.journal_sha,
                        size_bytes=0,
                    )
                sealed = SealedArtifactBundle(
                    bundle=bundle,
                    bundle_sha=bundle_sha,
                    store_dir=self._state_dir(),
                    files=files_map,
                    blob_paths={},
                    events_result=EventsReadResult(
                        events=tuple(bundle.trials),
                        seq_hashes=seq_hashes,
                        highest_seq=highest_seq,
                        missing_seqs=(),
                        has_partial_tail=False,
                        bytes_read=0,
                    ),
                    total_bytes_sealed=sum(f.size_bytes for f in bundle.files),
                    undeclared_files=(),
                )
        except (ExchangeError, ResearchBackendError, OSError, ValueError) as exc:
            allocator.settle_all_for_attempt(
                attempt.attempt_id,
                search_usage=BudgetUsage(
                    wall_seconds=allocator.elapsed_wall_seconds(attempt),
                    parallelism=request.effective_budget.parallelism,
                    source="supervisor",
                ),
                replay_usage=None,
                settlement_suffix="collect_failed",
            )
            return self._pause_infra_aborted(
                spec=spec,
                attempt=attempt,
                reason=f"Failed to seal/collect research artifacts for {spec.id}: {exc}",
            )

        if attempt.bundle_sha and sealed.bundle_sha != attempt.bundle_sha:
            allocator.release_all_for_attempt(
                attempt.attempt_id, settlement_suffix="bundle_changed"
            )
            return self._pause_infra_aborted(
                spec=spec, attempt=attempt, reason="Sealed bundle changed during audit recovery."
            )

        # Persist any trials present in bundle that were not yet streamed; fail closed on tampering.
        try:
            if (
                request.effective_budget.trials
                and len(sealed.bundle.trials) > request.effective_budget.trials
            ):
                raise ValueError("Search trial reservation exceeded")
            for trial in sealed.bundle.trials:
                self.runtime.store.record_research_trial(
                    lease_generation=attempt.lease_generation,
                    attempt_id=attempt.attempt_id,
                    project_id=attempt.project_id,
                    spec_id=spec.id,
                    run_id=attempt.run_id,
                    trial=trial,
                    seq_hash=compute_event_seq_hash(trial),
                    owner=spec.owner,
                )
        except ValueError as exc:
            allocator.settle_all_for_attempt(
                attempt.attempt_id,
                search_usage=BudgetUsage(
                    wall_seconds=allocator.elapsed_wall_seconds(attempt),
                    trials=len(sealed.bundle.trials),
                    parallelism=request.effective_budget.parallelism,
                    output_bytes=int(sealed.total_bytes_sealed),
                    source="supervisor",
                ),
                replay_usage=None,
                settlement_suffix="trial_conflict",
            )
            return self._pause_infra_aborted(
                spec=spec,
                attempt=attempt,
                reason=f"Research trial integrity conflict for {spec.id}: {exc}",
            )

        # Settle search allocation strictly from supervisor-observed metrics.
        observed_workers = request.effective_budget.parallelism
        observed_fn = getattr(backend, "observed_parallelism", None)
        if callable(observed_fn):
            try:
                raw_workers = int(observed_fn(job_handle))
                observed_workers = allocator.validate_worker_parallelism(
                    attempt.attempt_id,
                    requested_workers=max(1, raw_workers),
                )
            except (ResearchBudgetError, ResearchBackendError, ValueError) as exc:
                allocator.settle_all_for_attempt(
                    attempt.attempt_id,
                    search_usage=BudgetUsage(
                        wall_seconds=allocator.elapsed_wall_seconds(attempt),
                        trials=len(sealed.bundle.trials),
                        parallelism=request.effective_budget.parallelism,
                        output_bytes=int(sealed.total_bytes_sealed),
                        source="supervisor",
                    ),
                    replay_usage=None,
                    settlement_suffix="parallelism_violation",
                )
                return self._pause_infra_aborted(
                    spec=spec,
                    attempt=attempt,
                    reason=f"Research worker parallelism violation for {spec.id}: {exc}",
                )

        search_usage = BudgetUsage(
            wall_seconds=allocator.elapsed_wall_seconds(attempt),
            trials=len(sealed.bundle.trials),
            parallelism=observed_workers,
            output_bytes=int(sealed.total_bytes_sealed),
            source="supervisor",
        )
        allocator.settle(
            attempt.attempt_id,
            allocation_id=search_allocation_id_for(attempt.attempt_id),
            settlement_id="settle:search",
            phase="search",
            usage=search_usage,
        )

        # Check cancellation again before auditing.
        live_att = self.runtime.store.get_research_attempt(attempt.attempt_id)
        if (
            live_att is None
            or live_att.lease_generation != attempt.lease_generation
            or live_att.substate == "cancelled"
        ):
            cancelled_run = self.runtime.store.get_run(attempt.run_id)
            assert cancelled_run is not None
            return cancelled_run

        auditing_att = self.runtime.store.update_research_attempt(
            attempt.attempt_id,
            attempt.epoch,
            lease_generation=attempt.lease_generation,
            substate="auditing",
            bundle_sha=sealed.bundle_sha,
            expected_substates=("collecting", "auditing"),
        )
        if auditing_att is None:
            latest_run = self.runtime.store.get_run(attempt.run_id)
            assert latest_run is not None
            return latest_run
        attempt = auditing_att

        eval_plan = self._resolve_evaluation_plan(spec)
        if self._discovery_claim_resolver is not None:
            discovery_claim = self._discovery_claim_resolver(spec, sealed)
        elif isinstance(request.contract.task, DiscoveryTask):
            discovery_claim = extract_discovery_claim_from_bundle(sealed)
        else:
            discovery_claim = None
        verify_executor = self._resolve_verify_executor()
        if not isinstance(self.runtime.sandbox, GitWorktreeSandbox):
            allocator.release_all_for_attempt(
                attempt.attempt_id, settlement_suffix="unsupported_sandbox"
            )
            return self._pause_infra_aborted(
                spec=spec,
                attempt=attempt,
                reason=(
                    "Research audit requires a GitWorktreeSandbox for detached replay checkouts."
                ),
            )

        effective_verify_executor: VerifyExecutor | None = verify_executor
        if (
            verify_executor is not None
            and isinstance(request.contract.task, (OptimizationTask, FeasibilityTask))
            and attempt.deadline_at
        ):
            try:
                allocator.compute_subprocess_timeouts(
                    attempt,
                    idle_timeout_sec=float(self.runtime.config.verify_idle_timeout_sec),
                )
            except ResearchBudgetError as exc:
                allocator.settle(
                    attempt.attempt_id,
                    allocation_id=replay_allocation_id_for(attempt.attempt_id),
                    settlement_id="settle:replay_deadline_expired",
                    phase="replay",
                    usage=BudgetUsage(wall_seconds=0, parallelism=1, source="supervisor"),
                )
                return self._pause_infra_aborted(
                    spec=spec,
                    attempt=attempt,
                    reason=(
                        f"Research absolute deadline expired before confirmation replay for "
                        f"{spec.id}: {exc}"
                    ),
                )
            effective_verify_executor = _DeadlineBoundedReplayExecutor(
                verify_executor,
                deadline_at=attempt.deadline_at,
                idle_timeout_sec=float(self.runtime.config.verify_idle_timeout_sec),
            )

        try:
            audit_res = audit_research_bundle(
                request=request,
                spec=spec,
                sealed_bundle=sealed,
                policy=self.policy,
                sandbox=self.runtime.sandbox,
                verify_executor=effective_verify_executor,
                evaluation_plan=eval_plan,
                scorer=self._replay_scorer,
                stop_event=stop_event,
                discovery_claim=discovery_claim,
                source_snapshot_dir=staged.snapshot_dir if staged is not None else None,
            )
        except (ResearchAuditInfraError, ReplayIsolationError, WorkspaceError) as exc:
            replay_elapsed = max(0, int(time.monotonic() - t_audit_start))
            allocator.settle(
                attempt.attempt_id,
                allocation_id=replay_allocation_id_for(attempt.attempt_id),
                settlement_id="settle:replay_infra_error",
                phase="replay",
                usage=BudgetUsage(wall_seconds=replay_elapsed, parallelism=1, source="supervisor"),
            )
            return self._pause_infra_aborted(
                spec=spec,
                attempt=attempt,
                reason=f"Research audit infrastructure/isolation error for {spec.id}: {exc}",
            )

        # Persist verified finalist patch blob into controller immutable storage so clean-seed
        # PROMOTE can consume it long after `cleanup_staged_exchange` removes scratch/out dirs.
        if sealed.bundle.finalist_patch_sha:
            patch_blob_path = sealed.blob_paths.get(sealed.bundle.finalist_patch_sha)
            if patch_blob_path is not None and patch_blob_path.exists():
                try:
                    raw_patch = _open_regular_file_nofollow_bounded(
                        patch_blob_path,
                        max_bytes=request.effective_budget.output_bytes,
                        reject_hardlinks=False,
                    )
                    persist_verified_seed_blob(
                        self._state_dir(),
                        attempt_id=attempt.attempt_id,
                        seed_patch_sha=sealed.bundle.finalist_patch_sha,
                        patch_bytes=raw_patch,
                    )
                except (ExchangeError, ResearchSeedError, OSError):
                    pass

        # Run dedicated headless 0-Lessons Evidence Auditor & independent Skeptic pass.
        try:
            auditor_adapter, skeptic_adapter = resolve_evidence_audit_adapters(
                review_runner=self.runtime.review_runner,
                skeptic_verifier_runner=self.runtime.skeptic_verifier_runner,
                auditor_adapter=self._evidence_auditor_adapter,
                skeptic_adapter=self._evidence_skeptic_adapter,
            )
        except EvidenceAuditConfigError as exc:
            allocator.settle(
                attempt.attempt_id,
                allocation_id=replay_allocation_id_for(attempt.attempt_id),
                settlement_id="settle:replay_auditor_config_error",
                phase="replay",
                usage=BudgetUsage(
                    wall_seconds=max(0, int(time.monotonic() - t_audit_start)),
                    parallelism=1,
                    source="supervisor",
                ),
            )
            return self._pause_infra_aborted(
                spec=spec,
                attempt=attempt,
                reason=f"Research 0-Lessons auditor configuration error for {spec.id}: {exc}",
            )

        audit_timeout_sec: float = float(self.runtime.config.review_timeout_sec)
        if attempt.deadline_at:
            rem_wall = allocator.remaining_wall_seconds(attempt)
            audit_timeout_sec = min(audit_timeout_sec, float(rem_wall))

        combined_audit = run_evidence_audit_and_skeptic(
            request=request,
            spec=spec,
            sealed_bundle=sealed,
            deterministic_audit=audit_res,
            auditor_adapter=auditor_adapter,
            skeptic_adapter=skeptic_adapter,
            evaluation_plan=eval_plan,
            discovery_claim=discovery_claim,
            timeout_sec=audit_timeout_sec,
            stop_event=stop_event,
        )

        replay_elapsed = max(0, int(time.monotonic() - t_audit_start))
        replay_trials = (
            (
                audit_res.metric_summary.baseline_invocations
                + audit_res.metric_summary.candidate_invocations
            )
            if audit_res.metric_summary is not None
            else 0
        )
        # Publish completion and close the replay reservation in the same transaction.
        settle_replay = partial(
            allocator.settle,
            attempt.attempt_id,
            allocation_id=replay_allocation_id_for(attempt.attempt_id),
            settlement_id="settle:replay",
            phase="replay",
            usage=BudgetUsage(
                wall_seconds=replay_elapsed,
                trials=replay_trials,
                parallelism=1,
                source="supervisor",
            ),
        )

        # Final fence against concurrent cancellation before pausing at Gate #5.
        live_att = self.runtime.store.get_research_attempt(attempt.attempt_id)
        if (
            live_att is None
            or live_att.lease_generation != attempt.lease_generation
            or live_att.substate == "cancelled"
        ):
            cancelled_run = self.runtime.store.get_run(attempt.run_id)
            assert cancelled_run is not None
            return cancelled_run

        if stop_event.is_set() or (
            attempt.deadline_at and allocator.remaining_wall_seconds(attempt) <= 0
        ):
            settle_replay()
            return self._pause_infra_aborted(
                spec=spec, attempt=attempt, reason="Research audit cancelled or deadline expired."
            )
        det_payload = _serialize_audit_verdict_payload(audit_res)
        verdict_payload = combined_audit.to_verdict_payload(
            metric_summary_dict=det_payload.get("metric_summary"),
        )
        suggested_cli = (
            f"forgecruise research preview {spec.id} --action drop{self.runtime.cli_flag}"
        )
        paused = self.runtime.store.record_research_audit_and_pause(
            lease_generation=attempt.lease_generation,
            attempt_id=attempt.attempt_id,
            epoch=attempt.epoch,
            run_id=attempt.run_id,
            project_id=attempt.project_id,
            spec_id=spec.id,
            owner=spec.owner,
            bundle_sha=sealed.bundle_sha,
            audit_sha=combined_audit.verdict.audit_sha,
            auditor_report_sha=combined_audit.auditor_report_sha,
            skeptic_report_sha=combined_audit.skeptic_report_sha,
            verdict_payload=verdict_payload,
            reason=f"Research audit completed (finding={combined_audit.verdict.finding}): "
            f"{combined_audit.verdict.rationale}",
            suggested_cli=suggested_cli,
            finding=combined_audit.verdict.finding,
            admissible_actions=combined_audit.admissible_actions,
            settle_replay=settle_replay,
        )
        if paused is None:
            latest = self.runtime.store.get_run(attempt.run_id)
            assert latest is not None
            return latest
        return paused[0]

    def _pause_infra_aborted(
        self,
        *,
        spec: SpecContract | None,
        attempt: ResearchAttemptRecord,
        reason: str,
        outcome: str = "infra_aborted",
        new_substate: str | None = "failed",
        request_unrecoverable: bool = False,
    ) -> RunRecord:
        target_spec_id = spec.id if spec is not None else attempt.spec_id
        suggested_cli = (
            f"forgecruise research cancel {target_spec_id}{self.runtime.cli_flag}"
            if outcome == "lookup_uncertain"
            else (
                f"forgecruise research preview {target_spec_id} "
                f"--action drop{self.runtime.cli_flag}"
            )
        )
        paused = self.runtime.store.record_research_infra_pause(
            lease_generation=attempt.lease_generation,
            attempt_id=attempt.attempt_id,
            epoch=attempt.epoch,
            run_id=attempt.run_id,
            spec_id=target_spec_id,
            reason=reason,
            suggested_cli=suggested_cli,
            outcome=outcome,
            new_substate=new_substate,
            request_unrecoverable=request_unrecoverable,
        )
        if paused is None:
            latest = self.runtime.store.get_run(attempt.run_id)
            assert latest is not None
            return latest
        return paused[0]

    def execute_research_spec(
        self,
        spec: SpecContract,
        *,
        claimed_run: RunRecord | None = None,
        stop_event: threading.Event | None = None,
    ) -> RunRecord:
        """Execute an opt-in research SPIKE end-to-end with fenced two-step prelaunch."""
        if not is_research_spike(spec) or spec.is_promotion:
            raise ValueError(f"Spec {spec.id} is not admissible for research execution.")
        if not self.policy.enabled:
            raise ValueError(
                f"Spec {spec.id} is research-enabled but research_policy.enabled is false."
            )
        contract = spec.research
        assert contract is not None

        def held() -> bool:
            return self.runtime.store.get_spec_controls(
                spec.id
            ).held or self.runtime.store.has_pending_control_intent(
                spec.id, (ControlIntentKind.HOLD,)
            )

        run = claimed_run
        if run is None:
            if held():
                raise ValueError(f"Spec {spec.id} is currently held; refusing research launch.")
            claimed = self.claim_research_spec(spec, stop_event=stop_event)
            if claimed is None:
                raise ValueError(
                    f"Unable to claim research attempt for {spec.id} "
                    "(check approval, active runs, or budget ceilings)."
                )
            run = claimed[0]

        attempt = self.runtime.store.get_active_research_attempt(self.runtime.project_id, spec.id)
        if attempt is None or attempt.run_id != run.id:
            latest_run = self.runtime.store.get_run(run.id)
            if latest_run is not None and latest_run.phase == RunPhase.ABORTED:
                return latest_run
            raise ValueError(f"Active research attempt missing for {spec.id} ({run.id}).")

        if attempt.substate != "staging" or attempt.request_sha is not None or attempt.job_handle:
            raise ValueError(f"Research attempt {attempt.attempt_id} is no longer staging.")
        allocator = self._allocator(attempt)

        if compute_spec_sha(spec) != attempt.spec_sha:
            allocator.release_all_for_attempt(attempt.attempt_id, settlement_suffix="changed_spec")
            return self._pause_infra_aborted(
                spec=spec, attempt=attempt, reason="Research Spec changed since approval"
            )

        def stop_before_launch(attempt: ResearchAttemptRecord) -> RunRecord | None:
            expired = attempt.deadline_at and allocator.remaining_wall_seconds(attempt) <= 0
            if not (expired or (stop_event is not None and stop_event.is_set()) or held()):
                return None
            aborted = self.runtime.store.abort_absent_research_attempt(
                attempt,
                reason="Deadline expired before launch."
                if expired
                else "Stopped or held before research launch.",
                release=lambda: allocator.release_all_for_attempt(
                    attempt.attempt_id, settlement_suffix="held_before_launch"
                ),
            )
            return aborted or self.runtime.store.get_run(run.id) or run

        if stopped := stop_before_launch(attempt):
            return stopped

        # Verify backend allowlist & policy_sha BEFORE spawning.
        if contract.backend not in self.policy.allowed_backends:
            allocator.release_all_for_attempt(attempt.attempt_id, settlement_suffix="policy_reject")
            return self._pause_infra_aborted(
                spec=spec,
                attempt=attempt,
                reason=f"Research backend {contract.backend!r} is not in allowed_backends.",
            )
        try:
            expected_policy_sha = compute_research_policy_sha(
                backend=contract.backend,
                policy=self.policy,
            )
        except (ValueError, TypeError) as exc:
            allocator.release_all_for_attempt(attempt.attempt_id, settlement_suffix="policy_err")
            return self._pause_infra_aborted(
                spec=spec,
                attempt=attempt,
                reason=f"Invalid research policy_sha configuration: {exc}",
            )
        if contract.policy_sha != expected_policy_sha:
            allocator.release_all_for_attempt(
                attempt.attempt_id, settlement_suffix="policy_sha_mismatch"
            )
            return self._pause_infra_aborted(
                spec=spec,
                attempt=attempt,
                reason=(
                    f"Contract policy_sha ({contract.policy_sha}) does not match trusted "
                    f"policy_sha ({expected_policy_sha}) for backend {contract.backend!r}."
                ),
            )

        eval_plan = self._resolve_evaluation_plan(spec)
        try:
            if (
                self._evaluation_plan_resolver is not None
                and not isinstance(contract.task, DiscoveryTask)
                and eval_plan is None
            ):
                raise ResearchBudgetError("Missing or invalid controller-owned evaluation plan")
            split = allocator.plan_budget(
                contract.budget,
                replay_pairs=self._replay_pairs_for(spec, eval_plan),
            )
            backend = self._resolve_backend(contract.backend, for_dispatch=True)
            if isinstance(contract.task, (OptimizationTask, FeasibilityTask)):
                verify_executor = self._resolve_verify_executor()
                if verify_executor is None:
                    raise ReplayIsolationError(
                        "Type B/C research requires an explicit qualified VerifyExecutor "
                        "before search invocation."
                    )
                binding = self.policy.backend_bindings.get(contract.backend)
                search_iso = (
                    binding.isolation_mode
                    if binding is not None
                    else getattr(backend, "isolation_capability", None)
                )
                qualify_research_replay_executor(
                    verify_executor,
                    require_isolated=self.policy.require_isolated_for_untrusted,
                    search_isolation=search_iso,
                )
            request, staged, req_sha = self._build_and_stage_request(
                spec,
                attempt,
                search_budget=split.search_budget,
                evaluation_plan=eval_plan,
            )
        except (
            ResearchBudgetError,
            ResearchBackendError,
            ReplayIsolationError,
            ExchangeError,
            WorkspaceError,
        ) as exc:
            allocator.release_all_for_attempt(attempt.attempt_id, settlement_suffix="stage_failed")
            return self._pause_infra_aborted(
                spec=spec,
                attempt=attempt,
                reason=f"Research prelaunch preparation failed for {spec.id}: {exc}",
            )

        reg_fn = getattr(backend, "register_exchange", None)
        if callable(reg_fn):
            reg_fn(attempt.attempt_id, staged)

        try:
            with self._launch_lock:
                if stopped := stop_before_launch(attempt):
                    return stopped
                # Persist the launch intent before spawning.
                # Store-backed adapters (`_BaseFileExchangeResearchAdapter`) perform this CAS inside
                # `_persist_launch_intent` right after verifying `lookup()` finds no prior launch.
                adapter_owns_prelaunch = getattr(backend, "_store", None) is self.runtime.store
                if not adapter_owns_prelaunch:
                    prelaunched = self.runtime.store.finalize_research_prelaunch(
                        attempt.attempt_id,
                        attempt.epoch,
                        request_sha=req_sha,
                    )
                    if prelaunched is None:
                        latest_run = self.runtime.store.get_run(attempt.run_id)
                        assert latest_run is not None
                        return latest_run
                    attempt = prelaunched

                job = backend.ensure_started(request)
        except ResearchLookupUncertainError as exc:
            current_run = self.runtime.store.get_run(attempt.run_id)
            if current_run is not None and current_run.phase != RunPhase.RESEARCHING:
                return current_run
            allocator.retain_unknown(attempt.attempt_id, settlement_id="unknown:launch")
            return self._pause_infra_aborted(
                spec=spec,
                attempt=attempt,
                reason=f"Research backend launch status uncertain for {spec.id}: {exc}",
                outcome="lookup_uncertain",
                new_substate=None,
            )
        except (ResearchBackendError, OSError, ValueError) as exc:
            refreshed = self.runtime.store.get_research_attempt(attempt.attempt_id) or attempt
            if (
                refreshed.substate not in {"staging", "launching", "executing"}
                or refreshed.lease_generation != attempt.lease_generation
            ):
                return self.runtime.store.get_run(run.id) or run
            # Proven pre-spawn failure (still in `staging` with no `request_sha`): safe to release.
            if refreshed.substate == "staging" and refreshed.request_sha is None:
                allocator.release_all_for_attempt(
                    refreshed.attempt_id, settlement_suffix="launch_failed"
                )
                return self._pause_infra_aborted(
                    spec=spec,
                    attempt=refreshed,
                    reason=f"Research backend launch failed for {spec.id}: {exc}",
                )
            # Post-prelaunch failure: inspect backend state to distinguish confirmed terminal
            # spawn failure/absence from genuinely ambiguous/live jobs.
            probed: ResearchJob | None = None
            lookup_failed = False
            try:
                probed = _call_backend_lookup(
                    backend,
                    refreshed.attempt_id,
                    request_sha=req_sha,
                    epoch=refreshed.epoch,
                )
            except (ResearchLookupUncertainError, ResearchBackendError):
                lookup_failed = True
            if not lookup_failed and probed is None:
                allocator.release_all_for_attempt(
                    refreshed.attempt_id, settlement_suffix="launch_failed"
                )
                return self._pause_infra_aborted(
                    spec=spec,
                    attempt=refreshed,
                    reason=f"Research backend launch failed for {spec.id}: {exc}",
                )
            if not lookup_failed and probed is not None and probed.state == "failed":
                allocator.settle_all_for_attempt(
                    refreshed.attempt_id,
                    search_usage=BudgetUsage(
                        wall_seconds=allocator.elapsed_wall_seconds(refreshed),
                        parallelism=request.effective_budget.parallelism,
                        source="supervisor",
                    ),
                    replay_usage=None,
                    settlement_suffix="launch_failed",
                )
                return self._pause_infra_aborted(
                    spec=spec,
                    attempt=refreshed,
                    reason=f"Research backend launch failed for {spec.id}: {exc}",
                )
            if not lookup_failed and probed is not None and probed.state == "cancelled":
                allocator.settle_all_for_attempt(
                    refreshed.attempt_id,
                    search_usage=BudgetUsage(
                        wall_seconds=allocator.elapsed_wall_seconds(refreshed),
                        parallelism=request.effective_budget.parallelism,
                        source="supervisor",
                    ),
                    replay_usage=None,
                    settlement_suffix="launch_cancelled",
                )
                cancelled_res = self.runtime.store.cancel_research_attempt_in_store(
                    lease_generation=refreshed.lease_generation,
                    attempt_id=refreshed.attempt_id,
                    epoch=refreshed.epoch,
                    project_id=refreshed.project_id,
                    spec_id=spec.id,
                    owner=spec.owner,
                    actor=None,
                    reason=probed.detail or f"Research backend launch cancelled: {exc}",
                )
                if cancelled_res is not None:
                    return cancelled_res[0]
                latest = self.runtime.store.get_run(refreshed.run_id)
                assert latest is not None
                return latest
            allocator.retain_unknown(refreshed.attempt_id, settlement_id="unknown:launch_err")
            return self._pause_infra_aborted(
                spec=spec,
                attempt=refreshed,
                reason=(
                    f"Research backend launch failed with unconfirmed job absence for "
                    f"{spec.id}: {exc}"
                ),
                outcome="lookup_uncertain",
                new_substate=None,
            )

        updated = self.runtime.store.update_research_attempt(
            attempt.attempt_id,
            attempt.epoch,
            lease_generation=attempt.lease_generation,
            substate="executing",
            job_handle=job.job_handle,
            expected_substates=("launching", "executing"),
        )
        if updated is None:
            # A different owner may now be monitoring this same backend handle.
            latest_run = self.runtime.store.get_run(attempt.run_id)
            assert latest_run is not None
            return latest_run
        attempt = updated

        return self._monitor_and_complete(
            spec=spec,
            attempt=attempt,
            backend=backend,
            job=job,
            request=request,
            staged=staged,
            stop_event=stop_event,
        )

    def _monitor_and_complete(
        self,
        *,
        spec: SpecContract,
        attempt: ResearchAttemptRecord,
        backend: ResearchBackend,
        job: ResearchJob,
        request: ResearchRequest,
        staged: StagedExchangePaths | None,
        stop_event: threading.Event | None,
    ) -> RunRecord:
        allocator = self._allocator(attempt)
        last_renew = time.monotonic()

        while job.state in {"launching", "running"}:
            # Fence against concurrent cancellation.
            live_att = self.runtime.store.get_research_attempt(attempt.attempt_id)
            if (
                live_att is None
                or live_att.lease_generation != attempt.lease_generation
                or live_att.substate == "cancelled"
            ):
                latest = self.runtime.store.get_run(attempt.run_id)
                assert latest is not None
                return latest
            attempt = live_att

            if stop_event is not None and stop_event.is_set():
                # Daemon stop/drain: leave job running for crash-safe startup recovery.
                latest = self.runtime.store.get_run(attempt.run_id)
                assert latest is not None
                return latest

            # Drain events incrementally.
            if conflict := self._stream_trials(backend, spec, attempt, job):
                return conflict

            # Renew lease periodically.
            now_mono = time.monotonic()
            if now_mono - last_renew >= _LEASE_RENEW_INTERVAL_SEC:
                self.runtime.store.renew_research_attempt_lease(
                    attempt.attempt_id,
                    attempt.epoch,
                    lease_generation=attempt.lease_generation,
                    expected_substates=("launching", "executing"),
                )
                last_renew = now_mono

            # Enforce supervisor wall-clock deadline across restarts.
            if attempt.deadline_at and allocator.remaining_wall_seconds(attempt) <= 0:
                try:
                    job = backend.cancel(
                        job.job_handle, reason="Wall-clock budget deadline reached"
                    )
                    if job.state not in {"cancelled", "succeeded", "failed"}:
                        raise ResearchCancelError(
                            f"Backend cancel returned non-terminal state {job.state!r}"
                        )
                except (
                    ResearchCancelError,
                    ResearchLookupUncertainError,
                    ResearchBackendError,
                ) as exc:
                    allocator.retain_unknown(attempt.attempt_id, settlement_id="unknown:timeout")
                    return self._pause_infra_aborted(
                        spec=spec,
                        attempt=attempt,
                        reason=f"Research deadline cancel unconfirmed for {spec.id}: {exc}",
                        outcome="lookup_uncertain",
                        new_substate=None,
                    )
                break

            time.sleep(self._poll_interval_sec)
            try:
                job = backend.status(job.job_handle)
            except (ResearchLookupUncertainError, ResearchBackendError) as exc:
                allocator.retain_unknown(attempt.attempt_id, settlement_id="unknown:status")
                return self._pause_infra_aborted(
                    spec=spec,
                    attempt=attempt,
                    reason=f"Research job status uncertain for {spec.id}: {exc}",
                    outcome="lookup_uncertain",
                    new_substate=None,
                )

        # Drain any trailing events after exit.
        if conflict := self._stream_trials(backend, spec, attempt, job):
            return conflict

        # Re-check fence after loop exit.
        live_att = self.runtime.store.get_research_attempt(attempt.attempt_id)
        if (
            live_att is None
            or live_att.lease_generation != attempt.lease_generation
            or live_att.substate == "cancelled"
        ):
            latest = self.runtime.store.get_run(attempt.run_id)
            assert latest is not None
            return latest
        attempt = live_att

        if job.state == "cancelled":
            allocator.settle_all_for_attempt(
                attempt.attempt_id,
                search_usage=BudgetUsage(
                    wall_seconds=allocator.elapsed_wall_seconds(attempt),
                    parallelism=request.effective_budget.parallelism,
                    source="supervisor",
                ),
                settlement_suffix="cancelled",
            )
            res = self.runtime.store.cancel_research_attempt_in_store(
                lease_generation=attempt.lease_generation,
                attempt_id=attempt.attempt_id,
                epoch=attempt.epoch,
                project_id=attempt.project_id,
                spec_id=spec.id,
                owner=spec.owner,
                actor=None,
                reason=job.detail or "Research backend job cancelled.",
            )
            if res is not None:
                return res[0]
            latest = self.runtime.store.get_run(attempt.run_id)
            assert latest is not None
            return latest

        if job.state == "failed":
            allocator.settle_all_for_attempt(
                attempt.attempt_id,
                search_usage=BudgetUsage(
                    wall_seconds=allocator.elapsed_wall_seconds(attempt),
                    parallelism=request.effective_budget.parallelism,
                    source="supervisor",
                ),
                settlement_suffix="backend_failed",
            )
            return self._pause_infra_aborted(
                spec=spec,
                attempt=attempt,
                reason=(
                    f"Research backend job failed for {spec.id} "
                    f"(exit_code={job.exit_code}): {job.detail or 'backend failed'}"
                ),
            )

        return self._collect_and_audit(
            spec=spec,
            attempt=attempt,
            backend=backend,
            job_handle=job.job_handle,
            request=request,
            staged=staged,
            stop_event=stop_event,
        )

    def resume_recovered_research_attempt(
        self,
        spec: SpecContract,
        attempt: ResearchAttemptRecord,
        *,
        stop_event: threading.Event | None = None,
    ) -> RunRecord:
        """Resume monitoring a recovered live research job across daemon restarts."""
        allocator = self._allocator(attempt)
        try:
            backend = self._resolve_backend(attempt.backend)
            job = _call_backend_lookup(
                backend,
                attempt.attempt_id,
                request_sha=attempt.request_sha,
                epoch=attempt.epoch,
            )
        except (ResearchLookupUncertainError, ResearchBackendError) as exc:
            allocator.retain_unknown(attempt.attempt_id, settlement_id="unknown:resume_monitor")
            return self._pause_infra_aborted(
                spec=spec,
                attempt=attempt,
                reason=f"Research resume lookup failed for {spec.id}: {exc}",
                outcome="lookup_uncertain",
                new_substate=None,
            )
        if job is None:
            aborted = self.runtime.store.abort_absent_research_attempt(
                attempt,
                reason="Research backend confirmed job absent on monitor resume.",
                release=lambda: allocator.release_all_for_attempt(
                    attempt.attempt_id, settlement_suffix="resume_absent"
                ),
            )
            if aborted is not None:
                return aborted
            latest = self.runtime.store.get_run(attempt.run_id)
            assert latest is not None
            return latest
        req = self._load_request_for_recovery(attempt, spec)
        if req is None:
            if job.state in {"launching", "running"}:
                if attempt.deadline_at and allocator.remaining_wall_seconds(attempt) <= 0:
                    try:
                        cancelled_job = backend.cancel(
                            job.job_handle,
                            reason="Wall-clock budget deadline reached (request unrecoverable)",
                        )
                        if cancelled_job.state not in {"cancelled", "succeeded", "failed"}:
                            raise ResearchCancelError(
                                f"Backend cancel returned non-terminal state "
                                f"{cancelled_job.state!r}"
                            )
                        job = cancelled_job
                    except (
                        ResearchCancelError,
                        ResearchLookupUncertainError,
                        ResearchBackendError,
                    ) as exc:
                        allocator.retain_unknown(
                            attempt.attempt_id, settlement_id="unknown:resume_timeout"
                        )
                        return self._pause_infra_aborted(
                            spec=spec,
                            attempt=attempt,
                            reason=(
                                f"Research deadline cancel unconfirmed during monitor resume "
                                f"for {spec.id}: {exc}"
                            ),
                            outcome="lookup_uncertain",
                            new_substate=None,
                        )
                else:
                    # Live job must stay active (`new_substate=None`) with budget retained so
                    # reconciler continues enforcing `deadline_at` and cancel remains available!
                    allocator.retain_unknown(
                        attempt.attempt_id, settlement_id="unknown:resume_unrecoverable"
                    )
                    return self._pause_infra_aborted(
                        spec=spec,
                        attempt=attempt,
                        reason=(
                            f"Cannot reconstruct ResearchRequest for live attempt "
                            f"{attempt.attempt_id} (job={job.job_handle!r}); keeping attempt "
                            "active with retained budget until cancelled or terminated."
                        ),
                        request_unrecoverable=True,
                        outcome="lookup_uncertain",
                        new_substate=None,
                    )
            if job.state == "cancelled":
                allocator.settle_all_for_attempt(
                    attempt.attempt_id,
                    search_usage=BudgetUsage(
                        wall_seconds=allocator.elapsed_wall_seconds(attempt),
                        parallelism=1,
                        source="supervisor",
                    ),
                    settlement_suffix="resume_cancelled",
                )
                cancelled_res = self.runtime.store.cancel_research_attempt_in_store(
                    lease_generation=attempt.lease_generation,
                    attempt_id=attempt.attempt_id,
                    epoch=attempt.epoch,
                    project_id=attempt.project_id,
                    spec_id=spec.id,
                    owner=spec.owner,
                    actor=None,
                    reason=job.detail or "Research backend job cancelled during monitor resume.",
                )
                if cancelled_res is not None:
                    return cancelled_res[0]
                latest = self.runtime.store.get_run(attempt.run_id)
                assert latest is not None
                return latest
            # Job is confirmed exited (`failed` or `succeeded` with unrecoverable request).
            allocator.settle_all_for_attempt(
                attempt.attempt_id,
                search_usage=BudgetUsage(
                    wall_seconds=allocator.elapsed_wall_seconds(attempt),
                    parallelism=1,
                    source="supervisor",
                ),
                replay_usage=None,
                settlement_suffix="resume_unrecoverable",
            )
            return self._pause_infra_aborted(
                spec=spec,
                attempt=attempt,
                reason=(
                    f"Cannot reconstruct ResearchRequest for exited attempt "
                    f"{attempt.attempt_id} (job_state={job.state!r}) during monitor resume."
                ),
            )
        staged = self._exchanges_by_attempt.get(attempt.attempt_id)
        return self._monitor_and_complete(
            spec=spec,
            attempt=attempt,
            backend=backend,
            job=job,
            request=req,
            staged=staged,
            stop_event=stop_event,
        )

    # ------------------------------------------------------------------
    # Research-First Startup Crash & Pending-Outbox Recovery
    # ------------------------------------------------------------------

    def reconcile_research_state(
        self,
        *,
        exclude_run_ids: Collection[str] = (),
        defer_audits: bool = False,
    ) -> list[RunRecord]:
        """Run pending-outbox recovery AND active `research_attempts` recovery FIRST on startup."""
        recovered: list[RunRecord] = []
        excluded = set(exclude_run_ids)

        # 1. Startup Pending-Outbox Recovery (independent of `RunPhase` and `policy.enabled`).
        if self.runtime.store.list_pending_terminal_research_decisions(
            project_id=self.runtime.project_id
        ):
            outbox_results = recover_pending_research_outbox(
                store=self.runtime.store,
                spec_store=self.runtime.spec_store,
                sandbox=self.runtime.sandbox,
                state_dir=self._state_dir(),
                project_id=self.runtime.project_id,
            )
            for res in outbox_results:
                run = self.runtime.store.get_run(res.run_id)
                if run is not None:
                    recovered.append(run)

        # 2. Inspect ALL active `research_attempts` regardless of lease expiry.
        now_dt = datetime.now(UTC)
        for attempt in self.runtime.store.list_active_research_attempts(
            project_id=self.runtime.project_id
        ):
            if attempt.run_id in excluded:
                continue
            allocator = self._allocator(attempt)
            spec: SpecContract | None = None
            with contextlib.suppress(Exception):
                spec = self.runtime.spec_store.get_spec(attempt.spec_id)
            run = self.runtime.store.get_run(attempt.run_id)
            if run is None:
                continue

            # Already audited -> ensure run is at RESEARCH_DECISION_REQUIRED without re-auditing,
            # routing pre-FEAT-087 pending attempts (even when already paused at Gate #5) through
            # the identical 0-Lessons audit pipeline or fail-closed PROMOTE stripping.
            if attempt.substate == "awaiting_decision" or (
                attempt.audit_sha is not None and attempt.verdict_json is not None
            ):
                try:
                    verdict_meta = json.loads(attempt.verdict_json or "{}")
                except ValueError:
                    continue
                if (
                    not attempt.bundle_sha
                    or not attempt.audit_sha
                    or not isinstance(verdict_meta, dict)
                    or not verdict_meta.get("finding")
                ):
                    # An incomplete audit cannot be reconstructed by inventing a verdict.
                    continue

                # FEAT-087 attempts always persist explicit bool `evidence_audit_complete`;
                # legacy pre-FEAT-087 rows omit it (or set it to None).
                is_legacy_pre_087 = verdict_meta.get("evidence_audit_complete") is None
                already_paused = (
                    run.phase == RunPhase.NEEDS_HUMAN
                    and run.needs_human_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED
                )
                if already_paused and not is_legacy_pre_087:
                    continue

                if is_legacy_pre_087:
                    if defer_audits:
                        # Startup reconciliation owns legacy upgrades.
                        continue
                    deadline_live = (
                        not attempt.deadline_at or allocator.remaining_wall_seconds(attempt) > 0
                    )
                    if deadline_live and spec is not None and spec.research is not None:
                        req_rec = self._load_request_for_recovery(attempt, spec)
                        if req_rec is not None and attempt.job_handle:
                            with contextlib.suppress(
                                ResearchBackendError, ResearchLookupUncertainError
                            ):
                                rec_backend = self._resolve_backend(attempt.backend)
                                rec_job = _call_backend_lookup(
                                    rec_backend,
                                    attempt.attempt_id,
                                    request_sha=attempt.request_sha,
                                    epoch=attempt.epoch,
                                )
                                if rec_job is not None and rec_job.state == "succeeded":
                                    re_audited = self._collect_and_audit(
                                        spec=spec,
                                        attempt=attempt,
                                        backend=rec_backend,
                                        job_handle=rec_job.job_handle,
                                        request=req_rec,
                                        staged=self._exchanges_by_attempt.get(attempt.attempt_id),
                                        allow_reaudit_pending=True,
                                    )
                                    # An infra pause cannot overwrite a sealed audit. If the
                                    # same legacy verdict is still in flight, finish it via
                                    # the fail-closed recovery below instead of retrying it.
                                    current = self.runtime.store.get_research_attempt(
                                        attempt.attempt_id
                                    )
                                    if (
                                        current is None
                                        or current.epoch != attempt.epoch
                                        or current.lease_generation != attempt.lease_generation
                                        or current.substate not in {"collecting", "auditing"}
                                        or current.audit_sha != attempt.audit_sha
                                        or current.verdict_json != attempt.verdict_json
                                    ):
                                        recovered.append(re_audited)
                                        continue

                    # Pre-FEAT-087 attempt without a successful re-audit:
                    # strip PROMOTE & reusable_patch fail-closed without clobbering REWRITE/DEFER.
                    verdict_meta = dict(verdict_meta)
                    verdict_meta["evidence_audit_complete"] = False
                    verdict_meta["reusable_patch"] = False
                    verdict_meta["auditor_report_sha"] = None
                    verdict_meta["skeptic_report_sha"] = None
                    effective_admissible = [
                        a
                        for a in verdict_meta.get("admissible_actions", ["DROP", "DEFER"])
                        if str(a).upper() != "PROMOTE"
                    ] or ["DROP", "DEFER"]
                    verdict_meta["admissible_actions"] = effective_admissible
                    paused = self.runtime.store.record_research_audit_and_pause(
                        lease_generation=attempt.lease_generation,
                        attempt_id=attempt.attempt_id,
                        epoch=attempt.epoch,
                        run_id=attempt.run_id,
                        project_id=attempt.project_id,
                        spec_id=attempt.spec_id,
                        owner=spec.owner if spec else None,
                        bundle_sha=attempt.bundle_sha,
                        audit_sha=attempt.audit_sha,
                        auditor_report_sha=None,
                        skeptic_report_sha=None,
                        verdict_payload=verdict_meta,
                        reason=str(
                            verdict_meta.get("rationale")
                            or "Recovered pre-FEAT-087 research attempt (PROMOTE blocked)."
                        ),
                        suggested_cli=(
                            f"forgecruise research preview {attempt.spec_id} "
                            f"--action drop{self.runtime.cli_flag}"
                        ),
                        finding=str(verdict_meta["finding"]),
                        admissible_actions=effective_admissible,
                    )
                    if paused is not None:
                        recovered.append(paused[0])
                    continue

                # Already FEAT-087 audited, just crashed before pausing at Gate #5.
                effective_admissible = list(
                    verdict_meta.get("admissible_actions", ["DROP", "DEFER"])
                )
                paused = self.runtime.store.record_research_audit_and_pause(
                    lease_generation=attempt.lease_generation,
                    attempt_id=attempt.attempt_id,
                    epoch=attempt.epoch,
                    run_id=attempt.run_id,
                    project_id=attempt.project_id,
                    spec_id=attempt.spec_id,
                    owner=spec.owner if spec else None,
                    bundle_sha=attempt.bundle_sha,
                    audit_sha=attempt.audit_sha,
                    auditor_report_sha=attempt.auditor_report_sha,
                    skeptic_report_sha=attempt.skeptic_report_sha,
                    verdict_payload=verdict_meta,
                    reason=str(
                        verdict_meta.get("rationale")
                        or "Recovered already-audited research attempt."
                    ),
                    suggested_cli=(
                        f"forgecruise research preview {attempt.spec_id} "
                        f"--action drop{self.runtime.cli_flag}"
                    ),
                    finding=str(verdict_meta["finding"]),
                    admissible_actions=effective_admissible,
                )
                if paused is not None:
                    recovered.append(paused[0])
                continue

            # Proven never-launched (`staging` with `request_sha is None`): CAS FIRST, then release!
            if attempt.substate == "staging" and attempt.request_sha is None:
                aborted_run = self.runtime.store.abort_absent_research_attempt(
                    attempt,
                    reason="Interrupted during staging before launch. Reservation released.",
                    release=partial(
                        allocator.release_all_for_attempt,
                        attempt.attempt_id,
                        settlement_suffix="staging_recovery",
                    ),
                )
                if aborted_run is None:
                    continue
                self.runtime.record_step(
                    run.id,
                    0,
                    StepKind.RECOVERY,
                    StepStatus.PASSED,
                    "Released never-launched research staging reservation.",
                    outcome_code=StepOutcomeCode.PASSED.value,
                    duration_ms=0,
                    duration_measured=False,
                )
                self.runtime.store.append_event(
                    "run.recovered",
                    f"Released staging research attempt {attempt.attempt_id} ({attempt.spec_id}).",
                    spec_id=attempt.spec_id,
                    run_id=run.id,
                    payload={
                        "outcome": "research_staging_released",
                        "attempt_id": attempt.attempt_id,
                    },
                )
                recovered.append(aborted_run)
                continue

            # Launched (`launching` / `executing` / `collecting` / `auditing`): lookup backend!
            try:
                backend = self._resolve_backend(attempt.backend)
                job = _call_backend_lookup(
                    backend,
                    attempt.attempt_id,
                    request_sha=attempt.request_sha,
                    epoch=attempt.epoch,
                )
            except ResearchLookupUncertainError as exc:
                allocator.retain_unknown(attempt.attempt_id, settlement_id="unknown:reconcile")
                paused_run = self._pause_infra_aborted(
                    spec=spec,
                    attempt=attempt,
                    reason=f"Research lookup uncertain during recovery: {exc}",
                    outcome="lookup_uncertain",
                    new_substate=None,
                )
                recovered.append(paused_run)
                continue
            except ResearchBackendError as exc:
                allocator.retain_unknown(attempt.attempt_id, settlement_id="unknown:backend_err")
                paused_run = self._pause_infra_aborted(
                    spec=spec,
                    attempt=attempt,
                    reason=f"Research backend lookup error during recovery: {exc}",
                    outcome="lookup_uncertain",
                    new_substate=None,
                )
                recovered.append(paused_run)
                continue

            # Confirmed `None` (never spawned / absent): CAS FIRST, then release and mark aborted.
            if job is None:
                aborted_run = self.runtime.store.abort_absent_research_attempt(
                    attempt,
                    reason="Backend confirmed job absent at startup. Reservation released.",
                    release=partial(
                        allocator.release_all_for_attempt,
                        attempt.attempt_id,
                        settlement_suffix="confirmed_absent",
                    ),
                )
                if aborted_run is None:
                    continue
                self.runtime.store.append_event(
                    "run.recovered",
                    f"Aborted confirmed-absent research attempt {attempt.attempt_id}.",
                    spec_id=attempt.spec_id,
                    run_id=run.id,
                    payload={
                        "outcome": "research_absent_aborted",
                        "attempt_id": attempt.attempt_id,
                    },
                )
                recovered.append(aborted_run)
                continue

            # Running job: enforce wall-clock deadline first, then renew capped lease / takeover!
            if job.state in {"launching", "running"}:
                if attempt.deadline_at and allocator.remaining_wall_seconds(attempt) <= 0:
                    try:
                        cancelled_job = backend.cancel(
                            job.job_handle,
                            reason="Wall-clock budget deadline reached during recovery",
                        )
                        if cancelled_job.state not in {"cancelled", "succeeded", "failed"}:
                            raise ResearchCancelError(
                                f"Backend cancel returned non-terminal state "
                                f"{cancelled_job.state!r}"
                            )
                        job = cancelled_job
                    except (
                        ResearchCancelError,
                        ResearchLookupUncertainError,
                        ResearchBackendError,
                    ) as exc:
                        allocator.retain_unknown(
                            attempt.attempt_id, settlement_id="unknown:reconcile_timeout"
                        )
                        paused_run = self._pause_infra_aborted(
                            spec=spec,
                            attempt=attempt,
                            reason=(
                                f"Research deadline cancel unconfirmed during recovery for "
                                f"{attempt.spec_id}: {exc}"
                            ),
                            outcome="lookup_uncertain",
                            new_substate=None,
                        )
                        recovered.append(paused_run)
                        continue
                else:
                    if (
                        attempt.lookup_uncertain
                        and json.loads(attempt.verdict_json or "{}").get("request_unrecoverable")
                        and (spec is None or self._load_request_for_recovery(attempt, spec) is None)
                    ):
                        # Keep the existing pause and reservation until exit or deadline.
                        continue
                    lease_valid = _has_active_attempt_lease(attempt, now_dt=now_dt)
                    ttl_sec: float = float(DEFAULT_RUN_LEASE_TTL_SEC)
                    if attempt.deadline_at:
                        rem = allocator.remaining_wall_seconds(attempt, now=now_dt)
                        ttl_sec = max(1.0, min(ttl_sec, float(rem)))
                    renewed = self.runtime.store.renew_research_attempt_lease(
                        attempt.attempt_id,
                        attempt.epoch,
                        lease_generation=attempt.lease_generation,
                        lease_ttl_sec=ttl_sec,
                        recovered_handle=job.job_handle,
                        expected_substates=("launching", "executing"),
                    )
                    if renewed is None:
                        continue
                    if spec is not None:
                        conflict = self._stream_trials(backend, spec, renewed, job)
                        if conflict is not None:
                            recovered.append(conflict)
                            continue
                    if not lease_valid or renewed.lease_generation != attempt.lease_generation:
                        self.runtime.store.append_event(
                            "run.recovered",
                            f"Performed fenced expired-lease takeover for live research attempt "
                            f"{attempt.attempt_id} (handle={job.job_handle}).",
                            spec_id=attempt.spec_id,
                            run_id=run.id,
                            payload={
                                "outcome": "research_lease_takeover",
                                "attempt_id": attempt.attempt_id,
                                "job_handle": job.job_handle,
                            },
                        )
                        refreshed_run = self.runtime.store.get_run(run.id)
                        if refreshed_run is not None:
                            recovered.append(refreshed_run)
                    continue

            # Cancelled job on backend: settle & mark cancelled.
            if job.state == "cancelled":
                allocator.settle_all_for_attempt(
                    attempt.attempt_id,
                    search_usage=BudgetUsage(
                        wall_seconds=allocator.elapsed_wall_seconds(attempt),
                        parallelism=1,
                        source="supervisor",
                    ),
                    settlement_suffix="recovered_cancel",
                )
                cancelled_res = self.runtime.store.cancel_research_attempt_in_store(
                    lease_generation=attempt.lease_generation,
                    attempt_id=attempt.attempt_id,
                    epoch=attempt.epoch,
                    project_id=attempt.project_id,
                    spec_id=attempt.spec_id,
                    owner=spec.owner if spec else None,
                    actor=None,
                    reason=job.detail or "Recovered cancelled research job.",
                )
                if cancelled_res is not None:
                    recovered.append(cancelled_res[0])
                continue

            # Exited (`succeeded` / `failed`): collect + audit (or infra-abort).
            if job.state == "failed" or spec is None or spec.research is None:
                allocator.settle_all_for_attempt(
                    attempt.attempt_id,
                    search_usage=BudgetUsage(
                        wall_seconds=allocator.elapsed_wall_seconds(attempt),
                        parallelism=1,
                        source="supervisor",
                    ),
                    settlement_suffix="recovered_failed",
                )
                recovered.append(
                    self._pause_infra_aborted(
                        spec=spec,
                        attempt=attempt,
                        reason=(
                            f"Missing Spec {attempt.spec_id} for exited job ({job.state})."
                            if spec is None
                            else (
                                f"Recovered failed research job {job.job_handle} "
                                f"(exit_code={job.exit_code}): {job.detail or 'failed'}"
                            )
                        ),
                    )
                )
                continue

            # `succeeded`: reconstruct request from staged exchange (or cached) & collect+audit.
            req = self._load_request_for_recovery(attempt, spec)
            if req is None:
                allocator.settle_all_for_attempt(
                    attempt.attempt_id,
                    search_usage=BudgetUsage(
                        wall_seconds=allocator.elapsed_wall_seconds(attempt),
                        parallelism=1,
                        source="supervisor",
                    ),
                    replay_usage=None,
                    settlement_suffix="recovered_unrecoverable",
                )
                recovered.append(
                    self._pause_infra_aborted(
                        spec=spec,
                        attempt=attempt,
                        reason=(
                            f"Cannot reconstruct ResearchRequest for exited attempt "
                            f"{attempt.attempt_id} during recovery."
                        ),
                    )
                )
            elif defer_audits:
                # Periodic scans leave successful jobs to bounded monitor workers.
                self.runtime.store.renew_research_attempt_lease(
                    attempt.attempt_id,
                    attempt.epoch,
                    lease_generation=attempt.lease_generation,
                    recovered_handle=job.job_handle,
                )
            else:
                staged = self._exchanges_by_attempt.get(attempt.attempt_id)
                recovered.append(
                    self._collect_and_audit(
                        spec=spec,
                        attempt=attempt,
                        backend=backend,
                        job_handle=job.job_handle,
                        request=req,
                        staged=staged,
                    )
                )
        return recovered

    def _load_request_for_recovery(
        self,
        attempt: ResearchAttemptRecord,
        spec: SpecContract,
    ) -> ResearchRequest | None:
        if compute_spec_sha(spec) != attempt.spec_sha:
            return None
        if attempt.attempt_id in self._requests_by_attempt:
            return self._requests_by_attempt[attempt.attempt_id]
        exchange_root = self._state_dir() / "research" / "exchanges" / attempt.attempt_id
        in_dir = exchange_root / "in"
        req_path = in_dir / "request.json"
        program_path = in_dir / "program.md"
        public_plan_path = in_dir / "public_plan.json"
        snapshot_dir = in_dir / "snapshot"
        try:
            _assert_no_symlink_ancestors(req_path, label="recovery request")
            raw = parse_untrusted_json_file(req_path, max_bytes=DEFAULT_MAX_JSON_BYTES)
            req = ResearchRequest.model_validate(raw)
            if req.spec_sha != attempt.spec_sha:
                return None
            computed_req_sha = compute_research_request_sha(req)
            if attempt.request_sha is not None and computed_req_sha != attempt.request_sha:
                return None
            program_md = _open_regular_file_nofollow_bounded(
                program_path, max_bytes=DEFAULT_MAX_JSON_BYTES
            ).decode("utf-8")
            public_plan = parse_untrusted_json_file(
                public_plan_path, max_bytes=DEFAULT_MAX_JSON_BYTES
            )
            if not isinstance(public_plan, dict):
                return None
            _assert_no_symlink_ancestors(snapshot_dir, label="recovery snapshot")
            if snapshot_dir.is_symlink() or not snapshot_dir.is_dir():
                return None
            snap_sha = compute_tree_manifest_sha(snapshot_dir)
            computed_manifest_sha = compute_input_manifest_sha(
                snapshot_sha=snap_sha,
                program_md=program_md,
                public_plan=public_plan,
            )
            if computed_manifest_sha != req.input_manifest_sha:
                return None
            self._exchanges_by_attempt[attempt.attempt_id] = StagedExchangePaths(
                root=exchange_root,
                in_dir=in_dir,
                snapshot_dir=snapshot_dir,
                scratch_dir=exchange_root / "scratch",
                out_dir=exchange_root / "out",
                blobs_dir=exchange_root / "out" / "blobs",
                request_path=req_path,
                program_path=program_path,
                public_plan_path=public_plan_path,
                events_path=exchange_root / "out" / "events.jsonl",
                bundle_path=exchange_root / "out" / "bundle.json",
                request_sha=computed_req_sha,
                snapshot_sha=snap_sha,
                input_manifest_sha=computed_manifest_sha,
            )
            self._requests_by_attempt[attempt.attempt_id] = req
            return req
        except Exception:
            _ = spec
            return None

    # ------------------------------------------------------------------
    # Cancellation & Decision Facades (CLI + Scheduler Intents)
    # ------------------------------------------------------------------

    def cancel_research_spec(
        self,
        spec_id: str,
        *,
        attempt_id: str | None = None,
        epoch: int | None = None,
        actor: str | None = None,
        reason: str = "",
    ) -> ResearchCancelResult:
        """Confirm backend termination bound to `(attempt_id, epoch)`, settle budget, emit event."""
        authorized_actor = authorize_control_actor(
            self.runtime.config, ControlIntentKind.RESEARCH_CANCEL, actor
        )
        norm_id = spec_id.strip().upper()
        spec: SpecContract | None = None
        with contextlib.suppress(Exception):
            spec = self.runtime.spec_store.get_spec(norm_id)

        with self._launch_lock:
            return self._cancel_locked(norm_id, spec, attempt_id, epoch, authorized_actor, reason)

    def _cancel_locked(
        self,
        norm_id: str,
        spec: SpecContract | None,
        attempt_id: str | None,
        epoch: int | None,
        authorized_actor: str | None,
        reason: str,
    ) -> ResearchCancelResult:
        latest_att = self.runtime.store.get_latest_research_attempt(
            norm_id, project_id=self.runtime.project_id
        )
        if attempt_id is not None:
            target_att = self.runtime.store.get_research_attempt(attempt_id.strip())
            if (
                target_att is None
                or target_att.spec_id != norm_id
                or target_att.project_id != self.runtime.project_id
            ):
                raise ResearchCloseoutError(
                    f"Research attempt {attempt_id!r} not found for Spec {norm_id} "
                    f"(project={self.runtime.project_id!r})."
                )
            if epoch is not None and target_att.epoch != int(epoch):
                raise ResearchCloseoutError(
                    f"Stale research cancel: attempt {target_att.attempt_id!r} has epoch "
                    f"{target_att.epoch}, not requested epoch {epoch}."
                )
            if latest_att is not None and (
                latest_att.attempt_id != target_att.attempt_id
                or latest_att.epoch != target_att.epoch
            ):
                raise ResearchCloseoutError(
                    f"Stale research cancel targeting ({target_att.attempt_id}, epoch="
                    f"{target_att.epoch}); current attempt is ({latest_att.attempt_id}, "
                    f"epoch={latest_att.epoch})."
                )
        else:
            target_att = latest_att
            if target_att is None:
                raise ResearchCloseoutError(f"Spec {norm_id} has no research attempt to cancel.")
            if epoch is not None and target_att.epoch != int(epoch):
                raise ResearchCloseoutError(
                    f"Stale research cancel: latest attempt {target_att.attempt_id!r} has epoch "
                    f"{target_att.epoch}, not requested epoch {epoch}."
                )

        if target_att.substate in {"decided", "closed"}:
            raise ResearchCloseoutError(
                f"Cannot cancel {norm_id} ({target_att.attempt_id}): attempt is already "
                f"{target_att.substate!r}."
            )
        if target_att.substate == "cancelled":
            run = self.runtime.store.get_run(target_att.run_id)
            return ResearchCancelResult(
                spec_id=norm_id,
                run_id=target_att.run_id,
                attempt_id=target_att.attempt_id,
                epoch=target_att.epoch,
                substate="cancelled",
                run_phase=run.phase.value if run else RunPhase.ABORTED.value,
                reason=reason.strip() or "Already cancelled.",
            )

        allocator = self._allocator(target_att)
        never_launched = target_att.substate == "staging" and target_att.request_sha is None
        if (
            not never_launched
            and target_att.audit_sha is None
            and (
                target_att.job_handle is not None
                or target_att.substate in {"launching", "executing", "collecting", "auditing"}
            )
        ):
            try:
                backend = self._resolve_backend(target_att.backend)
                job = _call_backend_lookup(
                    backend,
                    target_att.attempt_id,
                    request_sha=target_att.request_sha,
                    epoch=target_att.epoch,
                )
                if job is not None and job.state not in {"cancelled", "succeeded", "failed"}:
                    cancelled_job = backend.cancel(
                        job.job_handle,
                        reason=reason.strip() or f"Cancelled by {authorized_actor or 'operator'}",
                    )
                    if cancelled_job.state not in {"cancelled", "succeeded", "failed"}:
                        raise ResearchCancelError(
                            f"Backend cancel returned non-terminal state {cancelled_job.state!r}"
                        )
            except (
                ResearchCancelError,
                ResearchLookupUncertainError,
                ResearchBackendError,
            ) as exc:
                allocator.retain_unknown(target_att.attempt_id, settlement_id="unknown:cancel")
                self._pause_infra_aborted(
                    spec=spec,
                    attempt=target_att,
                    reason=f"Cancellation unconfirmed for {norm_id}: {exc}",
                    outcome="lookup_uncertain",
                    new_substate=None,
                )
                raise ResearchCloseoutError(
                    f"Cannot confirm cancellation of {norm_id} ({target_att.attempt_id}): {exc}"
                ) from exc

        active_audit = self._active_audits.get(target_att.attempt_id)
        if active_audit is not None:
            stop, done = active_audit
            stop.set()
            done.wait()

        def settle_cancel() -> None:
            if never_launched:
                allocator.release_all_for_attempt(
                    target_att.attempt_id, settlement_suffix="cancelled_staging", phase="cancel"
                )
            else:
                allocator.settle_all_for_attempt(
                    target_att.attempt_id,
                    search_usage=BudgetUsage(
                        wall_seconds=allocator.elapsed_wall_seconds(target_att),
                        parallelism=1,
                        source="supervisor",
                    ),
                    replay_usage=None,
                    settlement_suffix="cancelled",
                )

        clean_reason = reason.strip() or "Cancelled via forgecruise research cancel."
        updated = self.runtime.store.cancel_research_attempt_in_store(
            lease_generation=target_att.lease_generation,
            attempt_id=target_att.attempt_id,
            epoch=target_att.epoch,
            project_id=target_att.project_id,
            spec_id=norm_id,
            owner=spec.owner if spec is not None else None,
            actor=authorized_actor,
            reason=clean_reason,
            staging_only=never_launched,
            settle=settle_cancel,
        )
        if updated is None:
            raise ResearchCloseoutError(
                f"Failed to persist cancellation for {norm_id} ({target_att.attempt_id})."
            )
        updated_run, updated_att = updated
        return ResearchCancelResult(
            spec_id=norm_id,
            run_id=updated_run.id,
            attempt_id=updated_att.attempt_id,
            epoch=updated_att.epoch,
            substate=updated_att.substate,
            run_phase=updated_run.phase.value,
            reason=clean_reason,
        )

    def show(self, spec_id: str) -> dict[str, Any]:
        return show_research_status(
            store=self.runtime.store,
            spec_store=self.runtime.spec_store,
            config=self.runtime.config,
            project_id=self.runtime.project_id,
            spec_id=spec_id,
        )

    def preview(
        self,
        spec_id: str,
        *,
        action: str,
        target_kind: SpecKind | str | None = None,
        reason: str = "",
        include_adr: bool = False,
        now_utc: datetime | None = None,
        pinned_date_override: str | None = None,
    ) -> ResearchDecisionPreview:
        return preview_research_decision(
            store=self.runtime.store,
            spec_store=self.runtime.spec_store,
            config=self.runtime.config,
            docs=self._require_docs_context(),
            sandbox=self.runtime.sandbox,
            project_id=self.runtime.project_id,
            spec_id=spec_id,
            action=action,
            target_kind=target_kind,
            reason=reason,
            include_adr=include_adr,
            now_utc=now_utc,
            pinned_date_override=pinned_date_override,
        )

    def _assert_no_live_job(self, attempt: ResearchAttemptRecord) -> None:
        if attempt.substate in {"launching", "executing", "collecting", "auditing"}:
            raise ResearchCloseoutError(
                f"Research attempt {attempt.attempt_id} is still active ({attempt.substate!r}); "
                "cancel it first."
            )
        if attempt.job_handle and attempt.substate != "cancelled":
            try:
                backend = self._resolve_backend(attempt.backend)
                job = _call_backend_lookup(
                    backend,
                    attempt.attempt_id,
                    request_sha=attempt.request_sha,
                    epoch=attempt.epoch,
                )
            except (ResearchLookupUncertainError, ResearchBackendError) as exc:
                raise ResearchCloseoutError(
                    f"Cannot verify no live job for {attempt.attempt_id}: {exc}"
                ) from exc
            if job is not None and job.state in {"launching", "running"}:
                raise ResearchCloseoutError(
                    f"Backend job {job.job_handle!r} is still {job.state!r}; cancel it first."
                )

    def decide(
        self,
        spec_id: str,
        *,
        action: str,
        expected_revision: int,
        expected_decision_sha: str,
        target_kind: SpecKind | str | None = None,
        reason: str = "",
        actor: str | None = None,
        include_adr: bool = False,
        now_utc: datetime | None = None,
        pinned_date_override: str | None = None,
    ) -> ResearchDecisionResult:
        return decide_research_spec(
            store=self.runtime.store,
            spec_store=self.runtime.spec_store,
            config=self.runtime.config,
            docs=self._require_docs_context(),
            sandbox=self.runtime.sandbox,
            project_id=self.runtime.project_id,
            spec_id=spec_id,
            action=action,
            expected_revision=expected_revision,
            expected_decision_sha=expected_decision_sha,
            target_kind=target_kind,
            reason=reason,
            actor=actor,
            include_adr=include_adr,
            now_utc=now_utc,
            pinned_date_override=pinned_date_override,
            check_no_live_job=self._assert_no_live_job,
        )
