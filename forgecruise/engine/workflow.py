"""Thin `WorkflowEngine` orchestrator facade composing the 6 core engine modules."""

from __future__ import annotations

import threading
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import Any

from forgecruise.config import ProjectConfig, WorkerRole
from forgecruise.engine._coding import CodingExecutor
from forgecruise.engine._controls import (
    run_abort_spec,
    run_approve_pr,
    run_claim_spec,
    run_handoff_worktree,
    run_poll_approved_prs,
    run_retry_spec,
    run_review_worktree,
)
from forgecruise.engine._helpers import LessonProvider, _normalize_worker_role
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.engine._stages import run_converge_stage, run_dispatch_stage, run_full_stage
from forgecruise.engine._tick import resolve_runner_wiring, run_engine_tick
from forgecruise.engine.convergence import ConvergenceLoop
from forgecruise.engine.merge_queue import MergeQueue
from forgecruise.engine.planner import WorkPlan, WorkPlanner
from forgecruise.engine.promotion import PromotionCoordinator
from forgecruise.engine.reconciler import RunReconciler
from forgecruise.handoff import ControlPlaneSyncer, GitStateChannel
from forgecruise.models import (
    CommandExecutionResult,
    HandoffEnvelope,
    Lesson,
    PathBoundaryCheck,
    PullRequestInfo,
    ReviewResult,
    RunRecord,
    RunStage,
    SpecContract,
)
from forgecruise.ports import AgentRunner, GitHostAdapter, WorkspaceSandbox
from forgecruise.review import ReviewOrchestrator
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitRepoLocks, GitWorktreeSandbox


class WorkflowEngine:
    """Thin orchestrator facade delegating to Planner, ConvergenceLoop, MergeQueue & Coords."""

    def __init__(
        self,
        *,
        repo_root: Path,
        config: ProjectConfig,
        spec_store: FilesystemSpecStore,
        store: RuntimeStore,
        sandbox: WorkspaceSandbox,
        runner: AgentRunner,
        host: GitHostAdapter,
        lesson_provider: LessonProvider | None = None,
        cli_project_flag: str = "",
        review_orchestrator: ReviewOrchestrator | None = None,
        skeptic_verifier_runner: AgentRunner | None = None,
        review_runner: AgentRunner | None = None,
        converge_runner: AgentRunner | None = None,
        converge_review_runner: AgentRunner | None = None,
        handoff_channel: GitStateChannel | None = None,
        control_plane_syncer: ControlPlaneSyncer | None = None,
        project_id: str | None = None,
        repo_locks: GitRepoLocks | None = None,
        agent_call_semaphore: threading.Semaphore | None = None,
    ) -> None:
        self.repo_root, self.config = repo_root, config
        self.spec_store, self.store = spec_store, store
        self.sandbox, self.runner, self.host = sandbox, runner, host
        self.skeptic_verifier_runner = skeptic_verifier_runner
        self.review_runner, self.converge_runner, self.converge_review_runner = (
            resolve_runner_wiring(
                config=config,
                runner=runner,
                review_runner=review_runner,
                converge_runner=converge_runner,
                converge_review_runner=converge_review_runner,
            )
        )
        self.handoff_channel, self.control_plane_syncer = handoff_channel, control_plane_syncer
        self.project_id = (project_id or config.project_name).strip() or config.project_name
        self._lesson_provider: LessonProvider = lesson_provider or (lambda _spec: [])
        self._cli_flag, self._claim_lock = cli_project_flag, threading.Lock()
        locks: GitRepoLocks = (
            repo_locks
            or getattr(sandbox, "repo_locks", None)
            or getattr(host, "repo_locks", None)
            or GitRepoLocks()
        )
        self.repo_locks = locks
        for obj in (sandbox, host, getattr(host, "_delegate", None)):
            if obj is not None and hasattr(obj, "repo_locks"):
                obj.repo_locks = locks
        self._agent_call_semaphore = agent_call_semaphore or (
            threading.Semaphore(config.max_concurrent_agent_calls)
            if config.max_concurrent_agent_calls is not None
            else None
        )
        if (
            isinstance(sandbox, GitWorktreeSandbox)
            and sandbox.verify_semaphore is None
            and config.max_concurrent_verify is not None
        ):
            sandbox.verify_semaphore = threading.Semaphore(config.max_concurrent_verify)

        self.review_orchestrator = review_orchestrator or ReviewOrchestrator(
            sandbox=sandbox,
            runner=self.review_runner,
            skeptic_verifier_runner=skeptic_verifier_runner,
            policy=config.review_policy,
            review_timeout_sec=config.review_timeout_sec,
            agent_call_semaphore=self._agent_call_semaphore,
        )
        self.runtime = EngineRuntime(
            repo_root=repo_root,
            config=config,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=runner,
            review_runner=self.review_runner,
            converge_runner=self.converge_runner,
            converge_review_runner=self.converge_review_runner,
            skeptic_verifier_runner=skeptic_verifier_runner,
            review_orchestrator=self.review_orchestrator,
            host=host,
            lesson_provider=self._lesson_provider,
            handoff_channel=handoff_channel,
            control_plane_syncer=control_plane_syncer,
            project_id=self.project_id,
            cli_flag=cli_project_flag,
            repo_locks=locks,
            agent_call_semaphore=self._agent_call_semaphore,
        )
        self.coding_executor = CodingExecutor(self.runtime)
        self.convergence = ConvergenceLoop(self.runtime, self.coding_executor)
        self.merge_queue = MergeQueue(self.runtime)
        self.promotion = PromotionCoordinator(self.runtime, self.convergence, self.merge_queue)
        self.planner = WorkPlanner(
            self.runtime, is_promotion_drained=self.promotion.is_promotion_drained
        )
        self.reconciler = RunReconciler(self.runtime)

    def sync_specs(self) -> list[SpecContract]:
        return self.runtime.sync_specs()

    def sync_control_plane(self) -> None:
        self.runtime.sync_control_plane()

    def _read_handoff_envelopes(self, *, pull_first: bool = False) -> dict[str, HandoffEnvelope]:
        return self.runtime.read_handoff_envelopes(pull_first=pull_first)

    def _resolve_claim_stage(
        self,
        spec: SpecContract,
        *,
        effective_role: WorkerRole,
        envelopes_by_id: dict[str, HandoffEnvelope] | None = None,
    ) -> RunStage:
        return self.planner.resolve_claim_stage(
            spec, effective_role=effective_role, envelopes_by_id=envelopes_by_id
        )

    def _resolve_review_profile(self, *, stage: str, spec: SpecContract | None = None) -> str:
        return self.runtime.resolve_review_profile(stage=stage, spec=spec)

    def _resolve_verify_cmd(self, spec: SpecContract, *, stage: str) -> str:
        return self.runtime.resolve_verify_cmd(spec, stage=stage)

    def _resolve_verify_profile(self, spec: SpecContract, *, stage: str) -> str:
        return self.runtime.resolve_verify_profile(spec, stage=stage)

    def _fetch_target_origin(self) -> None:
        self.runtime.fetch_target_origin()

    def _sync_local_target_branch_from_origin(self, target_branch: str) -> None:
        self.runtime.sync_local_target_branch_from_origin(target_branch)

    def _push_target_branch_to_origin(
        self, cwd: Path, branch_name: str, *, force: bool = False
    ) -> None:
        self.runtime.push_target_branch_to_origin(cwd, branch_name, force=force)

    def _is_pr_ready_to_merge(self, target_branch: str, pr: PullRequestInfo) -> bool:
        return self.runtime.is_pr_ready_to_merge(target_branch, pr)

    def _is_promotion_drained(self, spec: SpecContract, all_specs: list[SpecContract]) -> bool:
        return self.promotion.is_promotion_drained(spec, all_specs)

    def _build_promotion_envelope(
        self, spec: SpecContract, merged_members: list[SpecContract]
    ) -> SpecContract:
        return self.promotion.build_promotion_envelope(spec, merged_members)

    def check_worktree_paths(
        self, spec: SpecContract, worktree_path: Path, *, base_sha: str | None = None
    ) -> PathBoundaryCheck:
        base = base_sha or self.sandbox.resolve_base_sha(worktree_path, spec.target_branch)
        return self.sandbox.check_path_boundaries(worktree_path, base, spec)

    def verify_worktree(
        self,
        spec: SpecContract,
        worktree_path: Path,
        *,
        stage: str = "dispatch",
        verify_cmd: str | None = None,
    ) -> CommandExecutionResult:
        cmd = verify_cmd or self.runtime.resolve_verify_cmd(spec, stage=stage)
        return self.sandbox.run_verify(worktree_path, cmd)

    def review_worktree(
        self, spec: SpecContract, worktree_path: Path, **kwargs: Any
    ) -> ReviewResult:
        return run_review_worktree(self.runtime, self.convergence, spec, worktree_path, **kwargs)

    def handoff_worktree(
        self, spec: SpecContract, worktree_path: Path, **kwargs: Any
    ) -> HandoffEnvelope:
        return run_handoff_worktree(self.runtime, spec, worktree_path, **kwargs)

    def inspect_pending_work(
        self,
        *,
        spec_id: str | None = None,
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
    ) -> list[dict[str, Any]]:
        return self.planner.inspect_pending_work(
            spec_id=spec_id, worker_role=worker_role, owner_filter=owner_filter
        )

    def reconcile_interrupted_runs(self) -> list[RunRecord]:
        return self.reconciler.reconcile_interrupted_runs()

    @staticmethod
    def sort_dispatch_candidates(specs: Sequence[SpecContract]) -> list[SpecContract]:
        return WorkPlanner.sort_dispatch_candidates(specs)

    @staticmethod
    def has_branch_promotion_conflict(
        candidate: SpecContract, running_specs: Sequence[SpecContract]
    ) -> bool:
        return WorkPlanner.has_branch_promotion_conflict(candidate, running_specs)

    def find_path_overlap_conflict(
        self, candidate: SpecContract, running_specs: Sequence[SpecContract]
    ) -> str | None:
        return self.planner.find_path_overlap_conflict(candidate, running_specs)

    def select_dispatchable_specs(
        self,
        *,
        max_slots: int,
        spec_id: str | None = None,
        in_flight_specs: Sequence[SpecContract] | None = None,
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
    ) -> tuple[list[SpecContract], list[tuple[str, str]]]:
        plans, deferred = self.planner.select_dispatchable_plans(
            max_slots=max_slots,
            spec_id=spec_id,
            in_flight_specs=in_flight_specs,
            worker_role=worker_role,
            owner_filter=owner_filter,
        )
        return [p.spec for p in plans], deferred

    def poll_approved_prs(
        self,
        *,
        spec_id: str | None = None,
        exclude_spec_ids: Collection[str] | None = None,
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
    ) -> list[RunRecord]:
        return run_poll_approved_prs(
            self.runtime,
            self.merge_queue,
            spec_id=spec_id,
            exclude_spec_ids=exclude_spec_ids,
            worker_role=worker_role,
            owner_filter=owner_filter,
        )

    def claim_spec_run(
        self, spec: SpecContract, *, stage: RunStage = RunStage.FULL, plan: WorkPlan | None = None
    ) -> tuple[RunRecord, list[Lesson]] | None:
        return run_claim_spec(
            self.runtime, self.planner, self._claim_lock, spec, stage=stage, plan=plan
        )

    def run_claimed_spec(
        self,
        spec: SpecContract,
        run: RunRecord,
        active_lessons: list[Lesson] | None = None,
        *,
        stop_event: threading.Event | None = None,
        worker_role: WorkerRole | str | None = None,
        plan: WorkPlan | None = None,
    ) -> RunRecord:
        role = _normalize_worker_role(worker_role, self.config.worker_role)
        bound = self.planner.consume_claimed_plan(run.id)
        p = plan if plan is not None else bound
        if spec.is_promotion:
            return self.execute_promotion(spec, claimed_run=run, stop_event=stop_event)
        if run.stage == RunStage.DISPATCH:
            return self.dispatch_spec(
                spec, claimed_run=run, active_lessons=active_lessons, stop_event=stop_event
            )
        if run.stage == RunStage.CONVERGE:
            return self.converge_spec(
                spec,
                handoff=p.handoff if p else None,
                pr=p.pr if p else None,
                worker_role=role,
                claimed_run=run,
                active_lessons=active_lessons,
                stop_event=stop_event,
                resume_verified=bool(p and p.stage == run.stage and p.resume_verified_converge),
            )
        return self.execute_spec(
            spec,
            worker_role=role,
            claimed_run=run,
            active_lessons=active_lessons,
            stop_event=stop_event,
        )

    def tick(
        self,
        *,
        spec_id: str | None = None,
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
    ) -> list[RunRecord]:
        return run_engine_tick(
            self.runtime,
            self.planner,
            sync_control_plane_fn=self.sync_control_plane,
            poll_approved_fn=self.poll_approved_prs,
            claim_fn=self.claim_spec_run,
            run_claimed_fn=self.run_claimed_spec,
            spec_id=spec_id,
            worker_role=worker_role,
            owner_filter=owner_filter,
        )

    def dispatch_spec(
        self,
        spec: SpecContract,
        *,
        claimed_run: RunRecord | None = None,
        active_lessons: list[Lesson] | None = None,
        stop_event: threading.Event | None = None,
    ) -> RunRecord:
        return run_dispatch_stage(
            self.runtime,
            self.coding_executor,
            self.convergence,
            spec=spec,
            claimed_run=claimed_run,
            active_lessons=active_lessons,
            stop_event=stop_event,
        )

    def execute_spec(
        self,
        spec: SpecContract,
        *,
        worker_role: WorkerRole | str | None = None,
        claimed_run: RunRecord | None = None,
        active_lessons: list[Lesson] | None = None,
        stop_event: threading.Event | None = None,
    ) -> RunRecord:
        if spec.is_promotion:
            return self.execute_promotion(spec, claimed_run=claimed_run, stop_event=stop_event)
        return run_full_stage(
            self.runtime,
            self.coding_executor,
            self.convergence,
            self.merge_queue,
            spec=spec,
            claimed_run=claimed_run,
            active_lessons=active_lessons,
            stop_event=stop_event,
        )

    def converge_spec(
        self,
        spec: SpecContract,
        *,
        handoff: HandoffEnvelope | None = None,
        pr: PullRequestInfo | None = None,
        worker_role: WorkerRole | str | None = None,
        claimed_run: RunRecord | None = None,
        active_lessons: list[Lesson] | None = None,
        stop_event: threading.Event | None = None,
        resume_verified: bool = False,
    ) -> RunRecord:
        if spec.is_promotion:
            return self.execute_promotion(spec, claimed_run=claimed_run, stop_event=stop_event)
        return run_converge_stage(
            self.runtime,
            self.convergence,
            self.merge_queue,
            spec=spec,
            handoff=handoff,
            pr=pr,
            worker_role=worker_role,
            claimed_run=claimed_run,
            active_lessons=active_lessons,
            stop_event=stop_event,
            resume_verified=resume_verified,
        )

    def execute_promotion(
        self,
        spec: SpecContract,
        *,
        claimed_run: RunRecord | None = None,
        stop_event: threading.Event | None = None,
    ) -> RunRecord:
        return self.promotion.execute_promotion(
            spec, claimed_run=claimed_run, stop_event=stop_event
        )

    def approve_pr(self, spec_id: str, *, approver: str = "engineer") -> RunRecord:
        return run_approve_pr(self.runtime, self.merge_queue, spec_id, approver=approver)

    def retry_spec(self, spec_id: str) -> SpecContract:
        self.planner.invalidate_plan(spec_id)
        return run_retry_spec(self.runtime, spec_id)

    def abort_spec(self, spec_id: str) -> SpecContract:
        self.planner.invalidate_plan(spec_id)
        return run_abort_spec(self.runtime, spec_id)
