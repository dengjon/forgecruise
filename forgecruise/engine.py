"""Autonomous workflow state machine, dependency gating, bounded autofix, and crash recovery."""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from forgecruise.config import (
    ENV_GITHUB_APP_PRIVATE_KEY,
    ENV_GITHUB_APP_PRIVATE_KEY_B64,
    ENV_GITHUB_APP_PRIVATE_KEY_PATH,
    HandoffMode,
    PrCreationMode,
    ProjectConfig,
    WorkerRole,
)
from forgecruise.handoff import (
    ClaimConflictError,
    ControlPlaneSyncer,
    GitStateChannel,
    HandoffError,
)
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    BaseSyncStrategy,
    CheckStatus,
    CodingRequest,
    CommandExecutionResult,
    DispatchMode,
    FindingDisposition,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    Lesson,
    MergeStrategy,
    NeedsHumanGate,
    PathBoundaryCheck,
    PullRequestInfo,
    PullRequestMetadata,
    PullRequestState,
    ReviewFinding,
    ReviewMode,
    ReviewResult,
    ReviewScopePolicy,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecStatus,
    StepKind,
    StepStatus,
    TimelineStep,
    compute_spec_sha,
    render_pr_metadata_comment,
    utc_now_iso,
)
from forgecruise.ports import AgentRunner, GitHostAdapter, WorkspaceSandbox
from forgecruise.review import (
    ReviewOrchestrator,
    build_issue_ledger,
    evaluate_convergence_progress,
    normalize_finding_fingerprint,
)
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import WorkspaceError

LessonProvider = Callable[[SpecContract], list[Lesson]]

_ACTIVE_HANDOFF_STATES: frozenset[HandoffState] = frozenset(
    {
        HandoffState.CLAIMING,
        HandoffState.RUNNING,
        HandoffState.CONVERGING,
        HandoffState.READY_FOR_CONVERGE,
    }
)


def _remote_git_env() -> dict[str, str]:
    """Build a non-interactive remote Git environment preserving SSH/HTTPS auth."""
    env = dict(os.environ)
    for key in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        ENV_GITHUB_APP_PRIVATE_KEY,
        ENV_GITHUB_APP_PRIVATE_KEY_B64,
        ENV_GITHUB_APP_PRIVATE_KEY_PATH,
    ):
        env.pop(key, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("LANG", "C.UTF-8")
    return env


def _step_id() -> str:
    return f"step-{uuid4().hex[:10]}"


def _excerpt(text: str, *, limit: int = 2400) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[:limit]}\n... [truncated]"


def _extract_project_id_from_flag(cli_project_flag: str) -> str | None:
    parts = cli_project_flag.strip().split()
    for idx, token in enumerate(parts):
        if token in {"--project", "-p"} and idx + 1 < len(parts):
            candidate = parts[idx + 1].strip()
            if candidate:
                return candidate
    return None


@dataclass(frozen=True)
class _PendingWorkItem:
    spec: SpecContract
    action: str
    stage: str
    pr: PullRequestInfo | None = None
    envelope: HandoffEnvelope | None = None
    latest_run: RunRecord | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        pr_number = (
            self.pr.number
            if self.pr is not None
            else (self.envelope.pr_number if self.envelope is not None else None)
        )
        head_sha = (
            self.pr.head_sha
            if self.pr is not None and self.pr.head_sha
            else (self.envelope.head_sha if self.envelope is not None else None)
        )
        return {
            "spec_id": self.spec.id,
            "title": self.spec.title,
            "action": self.action,
            "stage": self.stage,
            "target_branch": self.spec.target_branch,
            "owner": self.spec.owner,
            "dispatch_mode": self.spec.dispatch_mode.value,
            "is_promotion": self.spec.is_promotion,
            "pr_number": pr_number,
            "head_sha": head_sha,
            "reason": self.reason,
        }


class WorkflowEngine:
    """Single-writer orchestrator driving Specs across Dispatch and Converge stages."""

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
    ) -> None:
        self.repo_root = repo_root
        self.config = config
        self.spec_store = spec_store
        self.store = store
        self.sandbox = sandbox
        self.runner = runner
        self.review_runner: AgentRunner = review_runner or runner
        self.converge_runner: AgentRunner = converge_runner or runner
        self.converge_review_runner: AgentRunner = (
            converge_review_runner or converge_runner or review_runner or runner
        )
        self.host = host
        self.skeptic_verifier_runner = skeptic_verifier_runner
        self.handoff_channel = handoff_channel
        self.control_plane_syncer = control_plane_syncer
        self.project_id = (
            (project_id.strip() if project_id and project_id.strip() else None)
            or _extract_project_id_from_flag(cli_project_flag)
            or config.project_name
        )
        self._lesson_provider: LessonProvider = lesson_provider or (lambda _spec: [])
        self._cli_flag = cli_project_flag
        self.review_orchestrator = review_orchestrator or ReviewOrchestrator(
            sandbox=sandbox,
            runner=self.review_runner,
            skeptic_verifier_runner=skeptic_verifier_runner,
            policy=config.review_policy,
        )

    def sync_specs(self) -> list[SpecContract]:
        """Synchronize filesystem Spec contracts into SQLite `specs_index`."""
        specs = self.spec_store.list_specs(include_archived=True)
        self.store.sync_specs(specs)
        return specs

    def sync_control_plane(self) -> None:
        """Best-effort sync of Spec repo branch and `fc/state` when `handoff_mode == git_state`."""
        if self.config.handoff_mode != HandoffMode.GIT_STATE:
            return
        if self.control_plane_syncer is not None:
            self.control_plane_syncer.sync_specs_branch()
        if self.handoff_channel is not None:
            self.handoff_channel.pull()

    # ------------------------------------------------------------------
    # Reusable Deterministic Control-Plane Stage Primitives
    # ------------------------------------------------------------------

    def check_worktree_paths(
        self,
        spec: SpecContract,
        worktree_path: Path,
        *,
        base_sha: str | None = None,
    ) -> PathBoundaryCheck:
        """Deterministically evaluate diff paths in `worktree_path` against `spec`."""
        resolved_base = base_sha or self.sandbox.resolve_base_sha(worktree_path, spec.target_branch)
        return self.sandbox.check_path_boundaries(worktree_path, resolved_base, spec)

    def verify_worktree(
        self,
        spec: SpecContract,
        worktree_path: Path,
        *,
        stage: str = "dispatch",
        verify_cmd: str | None = None,
    ) -> CommandExecutionResult:
        """Run deterministic stage verification command inside `worktree_path`."""
        effective_cmd = self._resolve_verify_cmd(spec, stage=stage, verify_cmd=verify_cmd)
        return self.sandbox.run_verify(worktree_path, effective_cmd)

    def review_worktree(
        self,
        spec: SpecContract,
        worktree_path: Path,
        *,
        base_sha: str | None = None,
        round_num: int = 0,
        run_id: str | None = None,
        runner: AgentRunner | None = None,
        prev_head_sha: str | None = None,
        prior_findings: list[ReviewFinding] | None = None,
        review_mode: ReviewMode | None = None,
    ) -> ReviewResult:
        """Run an epistemically isolated 0-Lessons review via `ReviewOrchestrator`."""
        resolved_base = base_sha or self.sandbox.resolve_base_sha(worktree_path, spec.target_branch)
        head_sha = self.sandbox.get_head_sha(worktree_path)
        diff_text = self.sandbox.get_diff(worktree_path, resolved_base)
        boundary = self.sandbox.check_path_boundaries(worktree_path, resolved_base, spec)
        resolved_run_id = run_id or f"review-{spec.id.lower()}-{uuid4().hex[:6]}"

        orchestrator = self._resolve_review_orchestrator(runner)
        policy_override = None
        effective_round = round_num
        if review_mode == ReviewMode.FULL:
            policy_override = self.config.review_policy.model_copy(
                update={
                    "scope_policy": ReviewScopePolicy.FULL,
                    "shard_large_diffs": False,
                }
            )
        elif review_mode == ReviewMode.DELTA_VERIFY:
            policy_override = self.config.review_policy.model_copy(
                update={"scope_policy": ReviewScopePolicy.FROZEN_DELTA}
            )
            if prev_head_sha is not None:
                effective_round = max(1, round_num)
        elif review_mode == ReviewMode.SHARD:
            policy_override = self.config.review_policy.model_copy(
                update={"shard_large_diffs": True}
            )

        return orchestrator.execute_review(
            run_id=resolved_run_id,
            spec=spec,
            worktree_path=worktree_path,
            base_sha=resolved_base,
            head_sha=head_sha,
            round_num=effective_round,
            diff_text=diff_text,
            changed_files=boundary.changed_files,
            prev_head_sha=prev_head_sha,
            prior_findings=prior_findings,
            policy=policy_override,
        )

    def handoff_worktree(
        self,
        spec: SpecContract,
        worktree_path: Path,
        *,
        base_sha: str | None = None,
        branch_name: str | None = None,
        commit_message: str | None = None,
        coding_ms: int = 0,
        local_review_ms: int = 0,
        dispatch_rounds: int = 0,
        lessons_used: list[str] | None = None,
        ade_provider: str | None = None,
        ade_workspace_ref: str | None = None,
        ade_session_ref: str | None = None,
        reviewed_head_sha: str | None = None,
        review_profile: str | None = None,
        verify_profile: str | None = None,
        handoff_stage: HandoffStage = HandoffStage.HANDOFF,
        handoff_state: HandoffState = HandoffState.READY_FOR_CONVERGE,
    ) -> HandoffEnvelope:
        """Check paths, commit, push/open Bot PR, attach reference, and publish `fc/state`."""
        resolved_branch = branch_name or f"fc/{spec.id}-{spec.slug}"
        resolved_base = base_sha or self.sandbox.resolve_base_sha(worktree_path, spec.target_branch)

        # Deterministic path boundary check BEFORE committing or opening PR
        boundary = self.check_worktree_paths(spec, worktree_path, base_sha=resolved_base)
        if not boundary.passed:
            raise WorkspaceError(boundary.reason)

        message = commit_message or f"{spec.kind.value}: {spec.title} ({spec.id})"
        head_sha = self.sandbox.commit_all(worktree_path, message)

        ade_meta = self._safe_get_worktree_metadata(worktree_path)
        resolved_ade_provider = ade_provider or ade_meta.get("ade_provider")
        resolved_ade_workspace_ref = ade_workspace_ref or ade_meta.get("ade_workspace_ref")
        resolved_ade_session_ref = ade_session_ref or ade_meta.get("ade_session_ref")

        executor_host = self.config.resolved_host_id()
        spec_sha = compute_spec_sha(spec)
        resolved_lessons = list(lessons_used or [])
        resolved_review_profile = review_profile
        resolved_verify_profile = verify_profile
        resolved_reviewed_head = reviewed_head_sha

        pr_metadata = PullRequestMetadata(
            spec_id=spec.id,
            spec_sha=spec_sha,
            owner=spec.owner,
            dispatch_host=executor_host,
            dispatch_rounds=dispatch_rounds,
            coding_ms=coding_ms,
            lessons_used=resolved_lessons,
            review_profile=resolved_review_profile,
            verify_profile=resolved_verify_profile,
        )
        pr_body = self._render_spec_pr_body(spec, pr_metadata)

        pr: PullRequestInfo | None = None
        if self.config.pr_creation_mode == PrCreationMode.LOCAL_BOT:
            pr = self.host.ensure_pull_request(
                spec=spec,
                branch_name=resolved_branch,
                target_branch=spec.target_branch,
                head_sha=head_sha,
                body=pr_body,
            )
            if self._handoff_enabled() and isinstance(self.host, LocalGitAdapter):
                self._push_branch_to_origin(worktree_path, resolved_branch, force=True)
            self._safe_attach_worktree_reference(worktree_path, url=pr.url, kind="pull_request")
        else:
            # SHARED_BOT: push branch only; Converge opens the Bot PR
            self._push_branch_to_origin(worktree_path, resolved_branch, force=True)

        envelope = HandoffEnvelope(
            project_id=self.project_id,
            spec_id=spec.id,
            spec_sha=spec_sha,
            owner=spec.owner,
            executor_host=executor_host,
            stage=handoff_stage,
            state=handoff_state,
            branch_name=resolved_branch,
            pr_number=pr.number if pr is not None else None,
            pr_url=pr.url if pr is not None else None,
            head_sha=head_sha,
            reviewed_head_sha=resolved_reviewed_head,
            review_profile=resolved_review_profile,
            verify_profile=resolved_verify_profile,
            dispatch_rounds=dispatch_rounds,
            coding_ms=coding_ms,
            local_review_ms=local_review_ms,
            lessons_used=resolved_lessons,
            ade_provider=resolved_ade_provider,
            ade_workspace_ref=resolved_ade_workspace_ref,
            ade_session_ref=resolved_ade_session_ref,
        )
        if self._handoff_enabled():
            assert self.handoff_channel is not None
            self.handoff_channel.publish_envelope(envelope)
        return envelope

    def inspect_pending_work(
        self,
        *,
        spec_id: str | None = None,
        worker_role: WorkerRole | None = None,
        owner_filter: str | None = None,
    ) -> list[dict[str, Any]]:
        """Side-effect-free eligibility check sharing `tick()`'s exact gating rules."""
        effective_role = worker_role if worker_role is not None else self.config.worker_role
        effective_owner = self._resolve_effective_owner(owner_filter)
        specs = self.spec_store.list_specs(include_archived=True)
        envelopes = self._read_handoff_envelopes(pull_first=False)
        items = self._collect_pending_work(
            specs=specs,
            envelopes=envelopes,
            spec_id=spec_id,
            worker_role=effective_role,
            owner_filter=effective_owner,
            enforce_spec_review_mutation=False,
        )
        return [item.to_dict() for item in items]

    # ------------------------------------------------------------------
    # Startup Crash Recovery
    # ------------------------------------------------------------------

    def reconcile_interrupted_runs(self) -> list[RunRecord]:
        """Reconcile transient in-flight runs left behind by an interrupted process."""
        self.sync_specs()
        transient_phases = [phase for phase in RunPhase if phase.is_transient]
        interrupted = [
            run
            for run in self.store.list_runs(phases=transient_phases)
            if not (run.stage == RunStage.DISPATCH and run.finished_at is not None)
        ]
        recovered: list[RunRecord] = []

        for run in interrupted:
            existing_spec: SpecContract | None = None
            try:
                existing_spec = self.spec_store.get_spec(run.spec_id)
            except Exception:
                existing_spec = None

            is_pre_pr_promotion = (
                run.pr_number is None and existing_spec is not None and existing_spec.is_promotion
            )
            pr: PullRequestInfo | None = None
            if not is_pre_pr_promotion:
                try:
                    pr = self.host.get_pull_request(
                        branch_name=run.branch_name,
                        pr_number=run.pr_number,
                    )
                except Exception:
                    pr = None

            now = utc_now_iso()
            if pr is not None and pr.state == PullRequestState.MERGED:
                updated = self.store.update_run(
                    run.model_copy(
                        update={
                            "phase": RunPhase.MERGED,
                            "status_reason": "Recovered already-merged PR on startup.",
                            "finished_at": now,
                        }
                    )
                )
                self.store.add_step(
                    TimelineStep(
                        id=_step_id(),
                        run_id=run.id,
                        round_num=run.autofix_round,
                        kind=StepKind.RECOVERY,
                        status=StepStatus.PASSED,
                        summary="Reconciled interrupted run: PR was already merged.",
                        started_at=now,
                        finished_at=now,
                    )
                )
                if run.worktree_path:
                    wt = Path(run.worktree_path)
                    self._safe_report_worktree_status(
                        wt,
                        status="completed",
                        comment=f"Recovered merged PR for {run.spec_id}.",
                    )
                    self.sandbox.cleanup_worktree(wt)
                self.spec_store.archive_spec(run.spec_id)
                self._safe_clear_handoff(run.spec_id)
                self._safe_push_archive(run.spec_id)
                self.store.append_event(
                    "run.recovered",
                    f"Recovered merged run {run.id} for {run.spec_id}.",
                    spec_id=run.spec_id,
                    run_id=run.id,
                    payload={"outcome": "merged"},
                )
                recovered.append(updated)
            elif run.pr_number is None and (
                run.phase == RunPhase.CODING
                or (existing_spec is not None and existing_spec.is_promotion)
            ):
                # Interrupted before opening a PR: abort stale run and reset Spec to ready
                if run.worktree_path:
                    self.sandbox.cleanup_worktree(Path(run.worktree_path))
                updated = self.store.update_run(
                    run.model_copy(
                        update={
                            "phase": RunPhase.ABORTED,
                            "status_reason": "Interrupted before opening PR; reset to ready.",
                            "finished_at": now,
                        }
                    )
                )
                self.store.add_step(
                    TimelineStep(
                        id=_step_id(),
                        run_id=run.id,
                        round_num=run.autofix_round,
                        kind=StepKind.RECOVERY,
                        status=StepStatus.PASSED,
                        summary="Reset interrupted pre-PR run back to ready queue.",
                        started_at=now,
                        finished_at=now,
                    )
                )
                if existing_spec is not None and existing_spec.status in {
                    SpecStatus.ACTIVE,
                    SpecStatus.NEEDS_HUMAN,
                }:
                    self.spec_store.set_status(run.spec_id, SpecStatus.READY)
                self._safe_clear_handoff(run.spec_id)
                self.store.append_event(
                    "run.recovered",
                    f"Reset interrupted pre-PR run {run.id} ({run.spec_id}) to ready.",
                    spec_id=run.spec_id,
                    run_id=run.id,
                    payload={"outcome": "ready"},
                )
                recovered.append(updated)
            else:
                # Interrupted mid-flight with an active branch/PR: pause safely for human review
                reason = (
                    f"Process interrupted during {run.phase.value}; "
                    "reconciled to needs_human for explicit retry."
                )
                cli_hint = f"forgecruise run retry {run.spec_id}{self._cli_flag}"
                updated = self.store.update_run(
                    run.model_copy(
                        update={
                            "phase": RunPhase.NEEDS_HUMAN,
                            "needs_human_gate": NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                            "status_reason": reason,
                            "suggested_cli": cli_hint,
                        }
                    )
                )
                self.store.add_step(
                    TimelineStep(
                        id=_step_id(),
                        run_id=run.id,
                        round_num=run.autofix_round,
                        kind=StepKind.RECOVERY,
                        status=StepStatus.PASSED,
                        summary=reason,
                        started_at=now,
                        finished_at=now,
                    )
                )
                self.store.append_event(
                    "run.recovered",
                    reason,
                    spec_id=run.spec_id,
                    run_id=run.id,
                    payload={"outcome": "needs_human"},
                )
                recovered.append(updated)

        if recovered:
            self.sync_specs()
        return recovered

    # ------------------------------------------------------------------
    # Orchestration Tick & Role/Owner Routing
    # ------------------------------------------------------------------

    def tick(
        self,
        *,
        spec_id: str | None = None,
        worker_role: WorkerRole | None = None,
        owner_filter: str | None = None,
    ) -> list[RunRecord]:
        """Run one orchestration cycle respecting `worker_role`, `dispatch_mode`, and `owner`."""
        self.sync_control_plane()
        specs = self.sync_specs()
        by_id = {spec.id: spec for spec in specs}
        envelopes = self._read_handoff_envelopes(pull_first=False)
        effective_role = worker_role if worker_role is not None else self.config.worker_role
        effective_owner = self._resolve_effective_owner(owner_filter)
        processed: list[RunRecord] = []
        handled_spec_ids: set[str] = set()

        # 1. Converge-capable nodes: check awaiting-approval PRs (merge / external merge / push)
        if effective_role in {WorkerRole.ALL, WorkerRole.CONVERGE}:
            for spec in list(specs):
                if not self._matches_spec_filters(
                    spec, spec_id=spec_id, owner_filter=effective_owner
                ):
                    continue
                if spec.archived or spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED}:
                    continue
                latest = self.store.get_latest_run_for_spec(spec.id)
                item = self._check_awaiting_approval_item(spec, latest, all_specs=specs)
                if item is None:
                    continue
                assert latest is not None and item.pr is not None
                if item.action == "record_external_merge":
                    merged_run = self._record_external_merge(spec, latest, item.pr)
                    processed.append(merged_run)
                    handled_spec_ids.add(spec.id)
                    specs = self.sync_specs()
                    by_id = {entry.id: entry for entry in specs}
                    envelopes = self._read_handoff_envelopes(pull_first=False)
                elif item.action == "merge_approved":
                    merged_run = self._complete_merge(spec, latest, item.pr)
                    processed.append(merged_run)
                    handled_spec_ids.add(spec.id)
                    specs = self.sync_specs()
                    by_id = {entry.id: entry for entry in specs}
                    envelopes = self._read_handoff_envelopes(pull_first=False)
                elif item.action == "promotion_resume":
                    self._supersede_run_for_new_head(latest, item.pr.head_sha)
                    resumed_promo = self.execute_promotion(spec)
                    processed.append(resumed_promo)
                    handled_spec_ids.add(spec.id)
                    specs = self.sync_specs()
                    by_id = {entry.id: entry for entry in specs}
                    envelopes = self._read_handoff_envelopes(pull_first=False)
                elif item.action == "converge_resume":
                    self._supersede_run_for_new_head(latest, item.pr.head_sha)
                    resumed = self.converge_spec(
                        spec,
                        envelope=envelopes.get(spec.id),
                        pr=item.pr,
                        worker_role=effective_role,
                    )
                    if resumed is not None:
                        processed.append(resumed)
                        handled_spec_ids.add(spec.id)
                        specs = self.sync_specs()
                        by_id = {entry.id: entry for entry in specs}
                        envelopes = self._read_handoff_envelopes(pull_first=False)

        available_slots = max(0, self.config.max_concurrent_runs - self._active_run_count())

        # 2. Converge-capable nodes: pick up ready_for_converge handoffs, manual pushes & promotions
        if effective_role in {WorkerRole.ALL, WorkerRole.CONVERGE}:
            for spec in list(specs):
                if available_slots <= 0 and spec_id is None:
                    break
                if spec.id in handled_spec_ids:
                    continue
                if not self._matches_spec_filters(
                    spec, spec_id=spec_id, owner_filter=effective_owner
                ):
                    continue
                if spec.archived or spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED}:
                    continue

                latest = self.store.get_latest_run_for_spec(spec.id)
                if spec.is_promotion:
                    promo_item = self._check_promotion_item(
                        spec,
                        latest,
                        specs,
                        by_id,
                        enforce_spec_review_mutation=True,
                    )
                    if promo_item is None:
                        continue
                    finished_promo = self.execute_promotion(spec)
                    processed.append(finished_promo)
                    handled_spec_ids.add(spec.id)
                    available_slots = max(0, available_slots - 1)
                    specs = self.sync_specs()
                    by_id = {entry.id: entry for entry in specs}
                    envelopes = self._read_handoff_envelopes(pull_first=False)
                    continue

                conv_item = self._check_converge_item(
                    spec,
                    latest,
                    envelopes.get(spec.id),
                    effective_role,
                )
                if conv_item is None:
                    continue

                if conv_item.action == "record_external_merge":
                    assert latest is not None and conv_item.pr is not None
                    merged_run = self._record_external_merge(spec, latest, conv_item.pr)
                    processed.append(merged_run)
                    handled_spec_ids.add(spec.id)
                    specs = self.sync_specs()
                    by_id = {entry.id: entry for entry in specs}
                    envelopes = self._read_handoff_envelopes(pull_first=False)
                    continue

                if conv_item.action == "converge_resume" and latest is not None:
                    assert conv_item.pr is not None
                    self._supersede_run_for_new_head(latest, conv_item.pr.head_sha)

                converged = self.converge_spec(
                    spec,
                    envelope=conv_item.envelope,
                    pr=conv_item.pr,
                    worker_role=effective_role,
                )
                if converged is None:
                    continue
                processed.append(converged)
                handled_spec_ids.add(spec.id)
                available_slots = max(0, available_slots - 1)
                specs = self.sync_specs()
                by_id = {entry.id: entry for entry in specs}
                envelopes = self._read_handoff_envelopes(pull_first=False)

        # 3. Dispatch-capable nodes: dispatch ready non-promotion Specs whose deps are merged
        if effective_role in {WorkerRole.ALL, WorkerRole.DISPATCH}:
            for spec in list(specs):
                if available_slots <= 0 and spec_id is None:
                    break
                if spec.id in handled_spec_ids:
                    continue
                if not self._matches_spec_filters(
                    spec, spec_id=spec_id, owner_filter=effective_owner
                ):
                    continue
                latest = self.store.get_latest_run_for_spec(spec.id)
                disp_item = self._check_dispatch_item(
                    spec,
                    latest,
                    envelopes.get(spec.id),
                    by_id,
                    effective_role,
                    enforce_spec_review_mutation=True,
                )
                if disp_item is None:
                    continue

                if effective_role == WorkerRole.DISPATCH:
                    finished_run = self.dispatch_spec(spec)
                else:
                    finished_run = self._execute_spec_allowing_claim_skip(
                        spec, worker_role=effective_role
                    )
                if finished_run is None:
                    continue
                processed.append(finished_run)
                handled_spec_ids.add(spec.id)
                available_slots = max(0, available_slots - 1)
                specs = self.sync_specs()
                by_id = {entry.id: entry for entry in specs}
                envelopes = self._read_handoff_envelopes(pull_first=False)

        return processed

    # ------------------------------------------------------------------
    # Stage 1 (`Dispatch`) & Stage 2 (`Converge`) Execution State Machines
    # ------------------------------------------------------------------

    def execute_spec(self, spec: SpecContract) -> RunRecord:
        """Execute full Dispatch -> Converge lifecycle for `spec` on a single host."""
        if spec.is_promotion:
            return self.execute_promotion(spec)

        run, envelope = self._run_dispatch(
            spec,
            run_stage=RunStage.FULL,
            finalize_dispatch_only=False,
            skip_on_claim_conflict=False,
        )
        assert run is not None
        if envelope is None:
            return run
        converged = self.converge_spec(
            spec,
            envelope=envelope,
            existing_run=run,
            worker_role=WorkerRole.ALL,
        )
        assert converged is not None
        return converged

    def _execute_spec_allowing_claim_skip(
        self,
        spec: SpecContract,
        *,
        worker_role: WorkerRole,
    ) -> RunRecord | None:
        if spec.is_promotion:
            return self.execute_promotion(spec)
        run, envelope = self._run_dispatch(
            spec,
            run_stage=RunStage.FULL,
            finalize_dispatch_only=False,
            skip_on_claim_conflict=True,
        )
        if run is None:
            return None
        if envelope is None:
            return run
        return self.converge_spec(
            spec,
            envelope=envelope,
            existing_run=run,
            worker_role=worker_role,
        )

    def dispatch_spec(self, spec: SpecContract) -> RunRecord | None:
        """Run Stage 1 inner producer loop and hand off to Converge (or publish failure)."""
        if spec.is_promotion:
            return None
        run, _envelope = self._run_dispatch(
            spec,
            run_stage=RunStage.DISPATCH,
            finalize_dispatch_only=True,
            skip_on_claim_conflict=True,
        )
        return run

    def _run_dispatch(
        self,
        spec: SpecContract,
        *,
        run_stage: RunStage,
        finalize_dispatch_only: bool,
        skip_on_claim_conflict: bool,
    ) -> tuple[RunRecord | None, HandoffEnvelope | None]:
        """Execute Stage 1: Coding -> Path Check -> 0-Lessons Review -> Verify -> Handoff."""
        original_spec_raw = self.spec_store.resolve_spec_path(spec).read_text(encoding="utf-8")
        branch_name = f"fc/{spec.id}-{spec.slug}"
        executor_host = self.config.resolved_host_id()
        spec_sha = compute_spec_sha(spec)
        active_lessons = self._lesson_provider(spec)
        lesson_ids = [lesson.id for lesson in active_lessons]

        # Atomic fc/state claim when handoff_mode == git_state
        if self._handoff_enabled():
            assert self.handoff_channel is not None
            claim_env = HandoffEnvelope(
                project_id=self.project_id,
                spec_id=spec.id,
                spec_sha=spec_sha,
                owner=spec.owner,
                executor_host=executor_host,
                stage=HandoffStage.DISPATCH,
                state=HandoffState.RUNNING,
                branch_name=branch_name,
                lessons_used=lesson_ids,
            )
            try:
                self.handoff_channel.claim_spec(claim_env)
            except ClaimConflictError as exc:
                self.store.append_event(
                    "handoff.claim_conflict",
                    f"Skipped dispatch for {spec.id}: {exc}",
                    spec_id=spec.id,
                    payload={"owner_host": exc.owner_host or ""},
                )
                if skip_on_claim_conflict:
                    return None, None
                raise

        run_id = self.store.next_run_id()
        self.sync_specs()

        run = RunRecord(
            id=run_id,
            spec_id=spec.id,
            phase=RunPhase.CODING,
            stage=run_stage,
            branch_name=branch_name,
            target_branch=spec.target_branch,
            max_autofix_rounds=self.config.max_dispatch_autofix_rounds,
            executor_host=executor_host,
            lessons_used=lesson_ids,
        )
        self.store.create_run(run)
        self.store.append_event(
            "run.started",
            f"Started autonomous run {run.id} for {spec.id}.",
            spec_id=spec.id,
            run_id=run.id,
            payload={
                "stage": run_stage.value,
                "branch": branch_name,
                "lessons": lesson_ids,
                "executor_host": executor_host,
            },
        )

        # Lazy integration branch provisioning & cross-branch dependency ancestor check
        all_specs = self.spec_store.list_specs(include_archived=True)
        by_id = {item.id: item for item in all_specs}
        effective_base = self._resolve_effective_base(spec, all_specs)
        if not self.sandbox.branch_exists(spec.target_branch):
            if (
                not self.config.is_protected_branch(spec.target_branch)
                and effective_base is not None
            ):
                try:
                    created_sha = self.host.ensure_branch(
                        branch_name=spec.target_branch,
                        base_branch=effective_base,
                    )
                except Exception as exc:
                    reason = (
                        f"Failed to provision integration branch {spec.target_branch!r} "
                        f"from {effective_base!r}: {exc}"
                    )
                    return (
                        self._pause_dispatch_failure(
                            spec=spec,
                            run=run,
                            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                            reason=reason,
                            error_excerpt=_excerpt(str(exc)),
                            worktree_path=None,
                            dispatch_rounds=0,
                            spec_sha=spec_sha,
                        ),
                        None,
                    )
                self.store.append_event(
                    "branch.provisioned",
                    (
                        f"Provisioned integration branch {spec.target_branch!r} "
                        f"from {effective_base!r} ({created_sha[:8]})."
                    ),
                    spec_id=spec.id,
                    run_id=run.id,
                    payload={
                        "branch": spec.target_branch,
                        "base_branch": effective_base,
                        "sha": created_sha,
                    },
                )
            else:
                if self.config.is_protected_branch(spec.target_branch):
                    reason = (
                        f"Protected target branch {spec.target_branch!r} does not exist "
                        "and cannot be auto-provisioned."
                    )
                else:
                    reason = (
                        f"Target branch {spec.target_branch!r} does not exist and has no "
                        "base_branch or active Promotion Spec to provision from."
                    )
                return (
                    self._pause_dispatch_failure(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=reason,
                        error_excerpt=reason,
                        worktree_path=None,
                        dispatch_rounds=0,
                        spec_sha=spec_sha,
                    ),
                    None,
                )

        parent_branch = effective_base or self._resolve_branch_parent(spec, all_specs)
        if parent_branch is not None and spec.target_branch != parent_branch:
            for dep_id in spec.depends_on:
                dep_spec = by_id.get(dep_id)
                if (
                    dep_spec is not None
                    and dep_spec.status == SpecStatus.MERGED
                    and dep_spec.target_branch == parent_branch
                ):
                    merged_runs = self.store.list_runs(spec_id=dep_id, phases=[RunPhase.MERGED])
                    dep_sha = merged_runs[0].merge_sha if merged_runs else None
                    if (
                        dep_sha
                        and dep_sha != "merged"
                        and not self.sandbox.is_ancestor(dep_sha, spec.target_branch)
                    ):
                        reason = (
                            f"Integration branch {spec.target_branch!r} does not contain "
                            f"merged dependency {dep_id} ({dep_sha[:8]}) from "
                            f"{parent_branch!r}; sync {parent_branch!r} into "
                            f"{spec.target_branch!r} before retrying."
                        )
                        return (
                            self._pause_dispatch_failure(
                                spec=spec,
                                run=run,
                                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                                reason=reason,
                                error_excerpt=reason,
                                worktree_path=None,
                                dispatch_rounds=0,
                                spec_sha=spec_sha,
                            ),
                            None,
                        )

        try:
            worktree_path, base_sha = self.sandbox.prepare_worktree(
                spec.id, branch_name, spec.target_branch
            )
        except WorkspaceError as exc:
            return (
                self._pause_dispatch_failure(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=str(exc),
                    error_excerpt=_excerpt(str(exc)),
                    worktree_path=None,
                    dispatch_rounds=0,
                    spec_sha=spec_sha,
                ),
                None,
            )

        ade_meta = self._safe_get_worktree_metadata(worktree_path)
        run = self.store.update_run(
            run.model_copy(
                update={
                    "worktree_path": str(worktree_path),
                    "base_sha": base_sha,
                    "ade_provider": ade_meta.get("ade_provider"),
                    "ade_workspace_ref": ade_meta.get("ade_workspace_ref"),
                }
            )
        )
        self._safe_report_worktree_status(
            worktree_path,
            status="in_progress",
            comment=f"Dispatch coding started for {spec.id} ({run.id}).",
        )

        # Initial coding pass (round 0)
        coding_step = self.store.add_step(
            TimelineStep(
                id=_step_id(),
                run_id=run.id,
                round_num=0,
                kind=StepKind.CODING,
                status=StepStatus.RUNNING,
                summary=f"Running Coding Agent in isolated worktree ({branch_name})",
                lessons_injected=lesson_ids,
            )
        )
        try:
            coding_res = self.runner.run_coding(
                CodingRequest(
                    run_id=run.id,
                    spec=spec,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    round_num=0,
                    is_autofix=False,
                    session_ref=run.coding_session_ref,
                ),
                active_lessons,
            )
        except Exception as exc:
            self.store.update_step(
                coding_step.model_copy(
                    update={
                        "status": StepStatus.FAILED,
                        "summary": f"Coding runner failed: {exc}",
                        "finished_at": utc_now_iso(),
                    }
                )
            )
            return (
                self._pause_dispatch_failure(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=f"Coding runner failed: {exc}",
                    error_excerpt=_excerpt(str(exc)),
                    worktree_path=worktree_path,
                    dispatch_rounds=0,
                    spec_sha=spec_sha,
                ),
                None,
            )

        self.store.update_step(
            coding_step.model_copy(
                update={
                    "status": StepStatus.PASSED,
                    "summary": coding_res.summary,
                    "duration_ms": coding_res.duration_ms,
                    "output_excerpt": _excerpt(coding_res.output_log),
                    "finished_at": utc_now_iso(),
                }
            )
        )
        run = self.store.update_run(
            run.model_copy(
                update={
                    "coding_ms": run.coding_ms + coding_res.duration_ms,
                    "coding_session_ref": coding_res.session_ref or run.coding_session_ref,
                }
            )
        )

        # Bounded inner producer quality loop BEFORE opening PR or pushing
        round_num = 0
        prev_head_sha: str | None = None
        frozen_ledger: list[ReviewFinding] = []
        round_blocking_counts: list[int] = []
        round_fingerprints: list[set[str]] = []
        last_review_summary = ""
        dispatch_verify_cmd = self._resolve_verify_cmd(spec, stage="dispatch")
        dispatch_review_profile = self._resolve_review_profile(stage="dispatch")

        while True:
            self._enforce_spec_immutability(spec, original_spec_raw)

            # 1. Deterministic path boundary check BEFORE committing locally
            boundary = self.check_worktree_paths(spec, worktree_path, base_sha=base_sha)
            path_step_status = StepStatus.PASSED if boundary.passed else StepStatus.FAILED
            self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=round_num,
                    kind=StepKind.PATH_CHECK,
                    status=path_step_status,
                    summary=(
                        f"Path boundary check clean ({len(boundary.changed_files)} file(s))"
                        if boundary.passed
                        else boundary.reason
                    ),
                    finished_at=utc_now_iso(),
                )
            )
            run = self.store.update_run(
                run.model_copy(update={"changed_files": boundary.changed_files})
            )
            if not boundary.passed:
                return (
                    self._pause_dispatch_failure(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                        reason=boundary.reason,
                        error_excerpt=_excerpt(boundary.reason),
                        worktree_path=worktree_path,
                        dispatch_rounds=round_num,
                        spec_sha=spec_sha,
                    ),
                    None,
                )

            # 2. Local worktree commit (NOT pushed and NO PR created yet)
            commit_msg = (
                f"{spec.kind.value}: {spec.title} ({spec.id})"
                if round_num == 0
                else f"fix: address review and verification feedback (round {round_num})"
            )
            head_sha = self.sandbox.commit_all(worktree_path, commit_msg)
            diff_text = self.sandbox.get_diff(worktree_path, base_sha)
            run = self.store.update_run(run.model_copy(update={"head_sha": head_sha}))

            # 3. Epistemically Isolated Independent Code Review (ZERO lessons, ZERO session_ref)
            run = self._set_run_phase(run, RunPhase.IN_REVIEW)
            review_step = self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=round_num,
                    kind=StepKind.REVIEW,
                    status=StepStatus.RUNNING,
                    summary=f"Dispatching Independent Reviewer (round {round_num})",
                    lessons_injected=[],
                )
            )
            try:
                review_res = self._run_convergent_review(
                    run_id=run.id,
                    spec=spec,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    round_num=round_num,
                    diff_text=diff_text,
                    changed_files=boundary.changed_files,
                    prev_head_sha=prev_head_sha,
                    prior_findings=frozen_ledger,
                    runner=self.review_runner,
                )
            except Exception as exc:
                self.store.update_step(
                    review_step.model_copy(
                        update={
                            "status": StepStatus.FAILED,
                            "summary": f"Independent review failed: {exc}",
                            "finished_at": utc_now_iso(),
                        }
                    )
                )
                return (
                    self._pause_dispatch_failure(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=f"Independent review failed: {exc}",
                        error_excerpt=_excerpt(str(exc)),
                        worktree_path=worktree_path,
                        dispatch_rounds=round_num,
                        spec_sha=spec_sha,
                    ),
                    None,
                )

            self.store.add_findings(review_res.findings)
            last_review_summary = review_res.summary
            self.store.update_step(
                review_step.model_copy(
                    update={
                        "status": StepStatus.PASSED if review_res.passed else StepStatus.FAILED,
                        "summary": review_res.summary,
                        "duration_ms": review_res.duration_ms,
                        "output_excerpt": _excerpt(review_res.output_log),
                        "lessons_injected": [],
                        "finished_at": utc_now_iso(),
                    }
                )
            )
            run = self.store.update_run(
                run.model_copy(update={"review_ms": run.review_ms + review_res.duration_ms})
            )

            blocking = build_issue_ledger(review_res.findings)
            prev_head_sha = head_sha
            frozen_ledger = blocking
            round_blocking_counts.append(len(blocking))
            round_fingerprints.append({normalize_finding_fingerprint(item) for item in blocking})

            if not review_res.passed:
                findings_excerpt = _excerpt(
                    "\n".join(
                        f"- [{item.severity.value}] {item.file_path or '(general)'}: "
                        f"{item.title} — {item.detail}"
                        for item in blocking[:5]
                    )
                    or review_res.summary
                )
                if self.config.review_policy.enforce_monotonic_convergence:
                    converging, convergence_reason = evaluate_convergence_progress(
                        round_blocking_counts,
                        round_fingerprints,
                        max_stagnant_rounds=self.config.review_policy.max_stagnant_rounds,
                    )
                    if not converging:
                        return (
                            self._pause_dispatch_failure(
                                spec=spec,
                                run=run,
                                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                                reason=convergence_reason,
                                error_excerpt=findings_excerpt,
                                worktree_path=worktree_path,
                                dispatch_rounds=round_num,
                                spec_sha=spec_sha,
                            ),
                            None,
                        )
                if round_num >= self.config.max_dispatch_autofix_rounds:
                    titles = ", ".join(item.title for item in blocking[:3])
                    return (
                        self._pause_dispatch_failure(
                            spec=spec,
                            run=run,
                            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                            reason=(
                                f"Circuit breaker tripped after {round_num} autofix round(s); "
                                f"unresolved review findings: {titles}"
                            ),
                            error_excerpt=findings_excerpt,
                            worktree_path=worktree_path,
                            dispatch_rounds=round_num,
                            spec_sha=spec_sha,
                        ),
                        None,
                    )
                round_num += 1
                run, ok, fix_err = self._execute_autofix_round(
                    spec=spec,
                    run=run,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    round_num=round_num,
                    active_lessons=active_lessons,
                    prior_findings=blocking,
                    verify_failure_output="",
                    runner=self.runner,
                )
                if not ok:
                    self._publish_dispatch_failure_envelope(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=run.status_reason,
                        error_excerpt=_excerpt(fix_err),
                        worktree_path=worktree_path,
                        dispatch_rounds=round_num,
                        spec_sha=spec_sha,
                    )
                    return run, None
                continue

            # 4. Deterministic Local Verification
            run = self._set_run_phase(run, RunPhase.VERIFYING)
            recheck = self.check_worktree_paths(spec, worktree_path, base_sha=base_sha)
            if not recheck.passed:
                return (
                    self._pause_dispatch_failure(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                        reason=recheck.reason,
                        error_excerpt=_excerpt(recheck.reason),
                        worktree_path=worktree_path,
                        dispatch_rounds=round_num,
                        spec_sha=spec_sha,
                    ),
                    None,
                )

            verify_step = self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=round_num,
                    kind=StepKind.VERIFY,
                    status=StepStatus.RUNNING,
                    summary=f"Executing verify_cmd: {dispatch_verify_cmd}",
                )
            )
            cmd_res = self.verify_worktree(
                spec,
                worktree_path,
                stage="dispatch",
                verify_cmd=dispatch_verify_cmd,
            )
            verify_summary = (
                f"Local verification passed ({dispatch_verify_cmd})"
                if cmd_res.succeeded
                else f"Local verification failed (exit={cmd_res.exit_code})"
            )
            self.store.update_step(
                verify_step.model_copy(
                    update={
                        "status": StepStatus.PASSED if cmd_res.succeeded else StepStatus.FAILED,
                        "summary": verify_summary,
                        "duration_ms": cmd_res.duration_ms,
                        "output_excerpt": _excerpt(cmd_res.combined_output),
                        "finished_at": utc_now_iso(),
                    }
                )
            )
            run = self.store.update_run(
                run.model_copy(update={"verify_ms": run.verify_ms + cmd_res.duration_ms})
            )

            if not cmd_res.succeeded:
                failure_log = cmd_res.combined_output or verify_summary
                if round_num >= self.config.max_dispatch_autofix_rounds:
                    return (
                        self._pause_dispatch_failure(
                            spec=spec,
                            run=run,
                            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                            reason=(
                                f"Circuit breaker tripped: verification failed after "
                                f"{round_num} autofix round(s) ({dispatch_verify_cmd})."
                            ),
                            error_excerpt=_excerpt(failure_log),
                            worktree_path=worktree_path,
                            dispatch_rounds=round_num,
                            spec_sha=spec_sha,
                        ),
                        None,
                    )
                round_num += 1
                run, ok, fix_err = self._execute_autofix_round(
                    spec=spec,
                    run=run,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    round_num=round_num,
                    active_lessons=active_lessons,
                    prior_findings=[],
                    verify_failure_output=failure_log,
                    runner=self.runner,
                )
                if not ok:
                    self._publish_dispatch_failure_envelope(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=run.status_reason,
                        error_excerpt=_excerpt(fix_err),
                        worktree_path=worktree_path,
                        dispatch_rounds=round_num,
                        spec_sha=spec_sha,
                    )
                    return run, None
                continue

            # Inner loop green -> Handoff (path check + commit + push/PR + fc/state)
            try:
                envelope = self.handoff_worktree(
                    spec,
                    worktree_path,
                    base_sha=base_sha,
                    branch_name=branch_name,
                    commit_message=commit_msg,
                    coding_ms=run.coding_ms + run.autofix_ms,
                    local_review_ms=run.review_ms,
                    dispatch_rounds=round_num,
                    lessons_used=lesson_ids,
                    ade_provider=run.ade_provider,
                    ade_workspace_ref=run.ade_workspace_ref,
                    ade_session_ref=run.coding_session_ref,
                    reviewed_head_sha=head_sha,
                    review_profile=dispatch_review_profile,
                    verify_profile=dispatch_verify_cmd,
                    handoff_stage=(
                        HandoffStage.HANDOFF if finalize_dispatch_only else HandoffStage.CONVERGE
                    ),
                    handoff_state=(
                        HandoffState.READY_FOR_CONVERGE
                        if finalize_dispatch_only
                        else HandoffState.CONVERGING
                    ),
                )
            except WorkspaceError as exc:
                return (
                    self._pause_dispatch_failure(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                        reason=str(exc),
                        error_excerpt=_excerpt(str(exc)),
                        worktree_path=worktree_path,
                        dispatch_rounds=round_num,
                        spec_sha=spec_sha,
                    ),
                    None,
                )
            except Exception as exc:
                return (
                    self._pause_dispatch_failure(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=f"Dispatch handoff failed: {exc}",
                        error_excerpt=_excerpt(str(exc)),
                        worktree_path=worktree_path,
                        dispatch_rounds=round_num,
                        spec_sha=spec_sha,
                    ),
                    None,
                )

            pr_approved = False
            pr_mergeable = True
            if envelope.pr_number is not None:
                pr_info = self.host.get_pull_request(
                    branch_name=branch_name, pr_number=envelope.pr_number
                )
                if pr_info is not None:
                    pr_approved = pr_info.approved
                    pr_mergeable = pr_info.mergeable
                if last_review_summary:
                    self.host.post_comment(
                        pr_number=envelope.pr_number,
                        body=f"[Dispatch Independent Review] {last_review_summary}",
                    )
                pr_sync_summary = (
                    f"Synchronized PR #{envelope.pr_number} at "
                    f"{(envelope.head_sha or head_sha)[:8]}"
                )
            else:
                pr_sync_summary = (
                    f"Pushed branch {branch_name} at {(envelope.head_sha or head_sha)[:8]} "
                    "for Converge PR creation"
                )

            self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=round_num,
                    kind=StepKind.PR_SYNC,
                    status=StepStatus.PASSED if pr_mergeable else StepStatus.FAILED,
                    summary=pr_sync_summary,
                    diff_excerpt=_excerpt(diff_text),
                    finished_at=utc_now_iso(),
                )
            )
            run = self.store.update_run(
                run.model_copy(
                    update={
                        "head_sha": envelope.head_sha or head_sha,
                        "pr_number": envelope.pr_number,
                        "pr_url": envelope.pr_url,
                        "pr_approved": pr_approved,
                    }
                )
            )

            if not pr_mergeable:
                conflict_msg = (
                    f"PR #{envelope.pr_number} has a Git merge conflict with {spec.target_branch}."
                )
                return (
                    self._pause_dispatch_failure(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=conflict_msg,
                        error_excerpt=conflict_msg,
                        worktree_path=worktree_path,
                        dispatch_rounds=round_num,
                        spec_sha=spec_sha,
                    ),
                    None,
                )

            self._safe_report_worktree_status(
                worktree_path,
                status="in_review",
                comment=(
                    f"Handed off {spec.id} to Converge (PR #{envelope.pr_number})"
                    if envelope.pr_number is not None
                    else f"Handed off {spec.id} branch {branch_name} to Converge."
                ),
            )

            if finalize_dispatch_only:
                run = self.store.update_run(
                    run.model_copy(
                        update={
                            "phase": RunPhase.IN_REVIEW,
                            "status_reason": (
                                f"Handed off {spec.id} at {(envelope.head_sha or head_sha)[:8]} "
                                "to Converge."
                            ),
                            "finished_at": utc_now_iso(),
                        }
                    )
                )
                self.sync_specs()
                self.store.append_event(
                    "run.handed_off",
                    f"Dispatch handed off {spec.id} ({run.id}) to Converge.",
                    spec_id=spec.id,
                    run_id=run.id,
                    payload={
                        "pr_number": envelope.pr_number,
                        "head_sha": envelope.head_sha,
                        "executor_host": executor_host,
                    },
                )

            return run, envelope

    def converge_spec(
        self,
        spec: SpecContract,
        *,
        envelope: HandoffEnvelope | None = None,
        pr: PullRequestInfo | None = None,
        existing_run: RunRecord | None = None,
        worker_role: WorkerRole | None = None,
    ) -> RunRecord | None:
        """Run Stage 2 outer integration & governance loop for a handed-off or updated PR."""
        effective_role = worker_role if worker_role is not None else self.config.worker_role
        executor_host = self.config.resolved_host_id()
        current_spec_sha = compute_spec_sha(spec)
        original_spec_raw = self.spec_store.resolve_spec_path(spec).read_text(encoding="utf-8")

        resolved_envelope = envelope
        if resolved_envelope is None and self._handoff_enabled():
            assert self.handoff_channel is not None
            resolved_envelope = self.handoff_channel.get_envelope(
                self.project_id, spec.id, pull_first=False
            )

        branch_name = (
            (
                resolved_envelope.branch_name
                if resolved_envelope and resolved_envelope.branch_name
                else None
            )
            or (pr.branch_name if pr is not None else None)
            or (existing_run.branch_name if existing_run is not None else None)
            or f"fc/{spec.id}-{spec.slug}"
        )
        pr_number = (
            (pr.number if pr is not None else None)
            or (resolved_envelope.pr_number if resolved_envelope is not None else None)
            or (existing_run.pr_number if existing_run is not None else None)
        )
        resolved_pr = pr or self.host.get_pull_request(
            branch_name=branch_name,
            pr_number=pr_number,
        )

        # Claim Converge ownership on fc/state when taking over from Dispatch or manual push
        is_same_host_continuation = existing_run is not None
        already_claimed_converging = (
            is_same_host_continuation
            and resolved_envelope is not None
            and resolved_envelope.executor_host == executor_host
            and resolved_envelope.stage == HandoffStage.CONVERGE
            and resolved_envelope.state == HandoffState.CONVERGING
        )
        if (
            self._handoff_enabled()
            and not already_claimed_converging
            and (
                resolved_envelope is None
                or not resolved_envelope.spec_sha
                or resolved_envelope.spec_sha == current_spec_sha
            )
        ):
            assert self.handoff_channel is not None
            converge_claim = HandoffEnvelope(
                project_id=self.project_id,
                spec_id=spec.id,
                spec_sha=current_spec_sha,
                owner=spec.owner,
                executor_host=executor_host,
                stage=HandoffStage.CONVERGE,
                state=HandoffState.CONVERGING,
                branch_name=branch_name,
                pr_number=(
                    resolved_pr.number
                    if resolved_pr is not None
                    else (resolved_envelope.pr_number if resolved_envelope else None)
                ),
                pr_url=(
                    resolved_pr.url
                    if resolved_pr is not None
                    else (resolved_envelope.pr_url if resolved_envelope else None)
                ),
                head_sha=(
                    resolved_pr.head_sha
                    if resolved_pr is not None and resolved_pr.head_sha
                    else (resolved_envelope.head_sha if resolved_envelope else None)
                ),
                reviewed_head_sha=(
                    resolved_envelope.reviewed_head_sha if resolved_envelope else None
                ),
                review_profile=resolved_envelope.review_profile if resolved_envelope else None,
                verify_profile=resolved_envelope.verify_profile if resolved_envelope else None,
                dispatch_rounds=resolved_envelope.dispatch_rounds if resolved_envelope else 0,
                coding_ms=resolved_envelope.coding_ms if resolved_envelope else 0,
                local_review_ms=resolved_envelope.local_review_ms if resolved_envelope else 0,
                lessons_used=(list(resolved_envelope.lessons_used) if resolved_envelope else []),
                ade_provider=resolved_envelope.ade_provider if resolved_envelope else None,
                ade_workspace_ref=(
                    resolved_envelope.ade_workspace_ref if resolved_envelope else None
                ),
                ade_session_ref=resolved_envelope.ade_session_ref if resolved_envelope else None,
            )
            try:
                self.handoff_channel.claim_spec(converge_claim, allow_same_host_reclaim=True)
            except ClaimConflictError as exc:
                self.store.append_event(
                    "handoff.claim_conflict",
                    f"Skipped converge for {spec.id}: {exc}",
                    spec_id=spec.id,
                    payload={"owner_host": exc.owner_host or ""},
                )
                return None

        # Create or reuse RunRecord (importing coding_ms & lessons_used from handoff envelope)
        if existing_run is not None:
            run = existing_run
        else:
            imported_lessons = list(resolved_envelope.lessons_used) if resolved_envelope else []
            imported_coding_ms = resolved_envelope.coding_ms if resolved_envelope else 0
            run = RunRecord(
                id=self.store.next_run_id(),
                spec_id=spec.id,
                phase=RunPhase.VERIFYING,
                stage=RunStage.CONVERGE,
                branch_name=branch_name,
                target_branch=spec.target_branch,
                head_sha=(
                    resolved_pr.head_sha
                    if resolved_pr is not None and resolved_pr.head_sha
                    else (resolved_envelope.head_sha if resolved_envelope else None)
                ),
                max_autofix_rounds=self.config.max_autofix_rounds,
                pr_number=(
                    resolved_pr.number
                    if resolved_pr is not None
                    else (resolved_envelope.pr_number if resolved_envelope else None)
                ),
                pr_url=(
                    resolved_pr.url
                    if resolved_pr is not None
                    else (resolved_envelope.pr_url if resolved_envelope else None)
                ),
                pr_approved=resolved_pr.approved if resolved_pr is not None else False,
                executor_host=executor_host,
                ade_provider=resolved_envelope.ade_provider if resolved_envelope else None,
                ade_workspace_ref=(
                    resolved_envelope.ade_workspace_ref if resolved_envelope else None
                ),
                lessons_used=imported_lessons,
                coding_ms=imported_coding_ms,
            )
            self.store.create_run(run)
            self.store.append_event(
                "run.started",
                f"Started Converge run {run.id} for {spec.id}.",
                spec_id=spec.id,
                run_id=run.id,
                payload={
                    "stage": RunStage.CONVERGE.value,
                    "branch": branch_name,
                    "pr_number": run.pr_number,
                    "lessons": imported_lessons,
                    "executor_host": executor_host,
                },
            )

        # Already merged externally before converge started
        if resolved_pr is not None and resolved_pr.state == PullRequestState.MERGED:
            return self._record_external_merge(spec, run, resolved_pr)

        if resolved_pr is not None and resolved_pr.state == PullRequestState.CLOSED:
            reason = f"PR #{resolved_pr.number} for {spec.id} was closed before merge."
            return self._pause_converge_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=reason,
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                envelope=resolved_envelope,
                spec_sha=current_spec_sha,
            )

        # Verify spec_sha matches synced Spec contract
        if (
            resolved_envelope is not None
            and resolved_envelope.spec_sha
            and resolved_envelope.spec_sha != current_spec_sha
        ):
            drift_reason = (
                f"Spec contract drift detected for {spec.id}: handoff spec_sha "
                f"({resolved_envelope.spec_sha[:12]}) does not match synced contract "
                f"({current_spec_sha[:12]})."
            )
            return self._pause_converge_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=drift_reason,
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                envelope=resolved_envelope,
                spec_sha=current_spec_sha,
            )

        # Zero redundant work in single-host mode when role == all, same host, same commit/profiles
        expected_review_profile = self._resolve_review_profile(stage="converge")
        expected_verify_cmd = self._resolve_verify_cmd(spec, stage="converge")
        current_head_sha = (
            (resolved_pr.head_sha if resolved_pr is not None and resolved_pr.head_sha else None)
            or (resolved_envelope.head_sha if resolved_envelope else None)
            or run.head_sha
        )
        skip_redundant_review_verify = (
            effective_role == WorkerRole.ALL
            and resolved_envelope is not None
            and resolved_envelope.executor_host == executor_host
            and current_head_sha is not None
            and resolved_envelope.reviewed_head_sha == current_head_sha
            and resolved_envelope.review_profile == expected_review_profile
            and self.converge_review_runner is self.review_runner
            and resolved_envelope.verify_profile == expected_verify_cmd
        )

        if skip_redundant_review_verify:
            # Ensure Bot PR exists when pr_creation_mode == shared_bot even in single-host mode
            if resolved_pr is None and current_head_sha is not None:
                pr_body = self._render_spec_pr_body(
                    spec,
                    self._build_pr_metadata(
                        spec,
                        spec_sha=current_spec_sha,
                        envelope=resolved_envelope,
                        run=run,
                        review_profile=expected_review_profile,
                        verify_profile=expected_verify_cmd,
                    ),
                )
                try:
                    resolved_pr = self.host.ensure_pull_request(
                        spec=spec,
                        branch_name=branch_name,
                        target_branch=spec.target_branch,
                        head_sha=current_head_sha,
                        body=pr_body,
                        force_push=False,
                    )
                except Exception as exc:
                    return self._pause_converge_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=f"Failed to ensure Pull Request for {spec.id}: {exc}",
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        envelope=resolved_envelope,
                        spec_sha=current_spec_sha,
                    )
                if run.worktree_path:
                    self._safe_attach_worktree_reference(
                        Path(run.worktree_path), url=resolved_pr.url, kind="pull_request"
                    )
                run = self.store.update_run(
                    run.model_copy(
                        update={
                            "pr_number": resolved_pr.number,
                            "pr_url": resolved_pr.url,
                            "pr_approved": resolved_pr.approved,
                        }
                    )
                )

            if resolved_pr is not None:
                refreshed_pr = (
                    self.host.get_pull_request(
                        branch_name=branch_name, pr_number=resolved_pr.number
                    )
                    or resolved_pr
                )
                run = self.store.update_run(
                    run.model_copy(update={"pr_approved": refreshed_pr.approved})
                )
                if not refreshed_pr.mergeable:
                    return self._pause_converge_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=(
                            f"PR #{refreshed_pr.number} has merge conflicts with "
                            f"{spec.target_branch}."
                        ),
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        envelope=resolved_envelope,
                        spec_sha=current_spec_sha,
                    )
                if refreshed_pr.checks_status != CheckStatus.FAILED:
                    if not self._is_pr_ready_to_merge(spec.target_branch, refreshed_pr):
                        return self._pause_awaiting_pr_approval(
                            spec=spec,
                            run=run,
                            pr=refreshed_pr,
                            envelope=resolved_envelope,
                            spec_sha=current_spec_sha,
                        )
                    return self._complete_merge(spec, run, refreshed_pr)

        # Authoritative Converge execution: fetch branch into fresh worktree
        if is_same_host_continuation and run.worktree_path and Path(run.worktree_path).is_dir():
            worktree_path = Path(run.worktree_path)
            base_sha = run.base_sha or self.sandbox.resolve_base_sha(
                worktree_path, spec.target_branch
            )
        else:
            if not (isinstance(self.host, LocalGitAdapter) and not self._handoff_enabled()):
                try:
                    self._fetch_origin_branches([spec.target_branch, branch_name])
                except WorkspaceError as exc:
                    return self._pause_converge_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=str(exc),
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        envelope=resolved_envelope,
                        spec_sha=current_spec_sha,
                    )
            try:
                worktree_path, base_sha = self.sandbox.checkout_existing_branch(
                    spec.id, branch_name, spec.target_branch
                )
            except WorkspaceError as exc:
                return self._pause_converge_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=str(exc),
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    envelope=resolved_envelope,
                    spec_sha=current_spec_sha,
                )

        head_sha = self.sandbox.get_head_sha(worktree_path)
        ade_meta = self._safe_get_worktree_metadata(worktree_path)
        run = self.store.update_run(
            run.model_copy(
                update={
                    "worktree_path": str(worktree_path),
                    "base_sha": base_sha,
                    "head_sha": head_sha,
                    "ade_provider": run.ade_provider or ade_meta.get("ade_provider"),
                    "ade_workspace_ref": run.ade_workspace_ref or ade_meta.get("ade_workspace_ref"),
                }
            )
        )
        self._safe_report_worktree_status(
            worktree_path,
            status="in_progress",
            comment=f"Converge authoritative verification started for {spec.id} ({run.id}).",
        )

        active_lessons = self._lesson_provider(spec)
        round_num = 0
        prev_head_sha: str | None = None
        frozen_ledger: list[ReviewFinding] = []
        round_blocking_counts: list[int] = []
        round_fingerprints: list[set[str]] = []

        while True:
            self._enforce_spec_immutability(spec, original_spec_raw)

            # 1. Zero-trust path boundary check BEFORE opening PR or pushing autofix commits
            boundary = self.check_worktree_paths(spec, worktree_path, base_sha=base_sha)
            self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=round_num,
                    kind=StepKind.PATH_CHECK,
                    status=StepStatus.PASSED if boundary.passed else StepStatus.FAILED,
                    summary=(
                        f"Converge path check clean ({len(boundary.changed_files)} file(s))"
                        if boundary.passed
                        else boundary.reason
                    ),
                    finished_at=utc_now_iso(),
                )
            )
            run = self.store.update_run(
                run.model_copy(update={"changed_files": boundary.changed_files})
            )
            if not boundary.passed:
                return self._pause_converge_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                    reason=boundary.reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    envelope=resolved_envelope,
                    spec_sha=current_spec_sha,
                )

            # 2. Commit Converge autofix edits (round > 0) and ensure Bot PR exists/synced
            if round_num > 0:
                fix_msg = (
                    f"fix: address converge review and verification feedback (round {round_num})"
                )
                head_sha = self.sandbox.commit_all(worktree_path, fix_msg)
            else:
                head_sha = self.sandbox.get_head_sha(worktree_path)

            diff_text = self.sandbox.get_diff(worktree_path, base_sha)

            # Check mergeability against latest target_branch
            try:
                branch_mergeable, conflict_files, _commits_ahead = (
                    self.sandbox.check_branch_mergeability(branch_name, spec.target_branch)
                )
            except WorkspaceError:
                branch_mergeable, conflict_files = True, []

            if not branch_mergeable:
                files_text = ", ".join(conflict_files) if conflict_files else "(unresolved)"
                return self._pause_converge_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=(
                        f"Branch {branch_name!r} has merge conflicts with "
                        f"{spec.target_branch!r} in: {files_text}"
                    ),
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    envelope=resolved_envelope,
                    spec_sha=current_spec_sha,
                )

            if resolved_pr is None or round_num > 0:
                pr_body = self._render_spec_pr_body(
                    spec,
                    self._build_pr_metadata(
                        spec,
                        spec_sha=current_spec_sha,
                        envelope=resolved_envelope,
                        run=run,
                        review_profile=expected_review_profile,
                        verify_profile=expected_verify_cmd,
                    ),
                )
                try:
                    resolved_pr = self.host.ensure_pull_request(
                        spec=spec,
                        branch_name=branch_name,
                        target_branch=spec.target_branch,
                        head_sha=head_sha,
                        body=pr_body,
                        force_push=(round_num > 0),
                    )
                except Exception as exc:
                    return self._pause_converge_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=f"Failed to synchronize Pull Request for {spec.id}: {exc}",
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        envelope=resolved_envelope,
                        spec_sha=current_spec_sha,
                    )
                if (
                    round_num > 0
                    and self._handoff_enabled()
                    and isinstance(self.host, LocalGitAdapter)
                ):
                    try:
                        self._push_branch_to_origin(worktree_path, branch_name, force=True)
                    except WorkspaceError as exc:
                        return self._pause_converge_needs_human(
                            spec=spec,
                            run=run,
                            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                            reason=str(exc),
                            suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                            envelope=resolved_envelope,
                            spec_sha=current_spec_sha,
                        )
                self._safe_attach_worktree_reference(
                    worktree_path, url=resolved_pr.url, kind="pull_request"
                )
                self.store.add_step(
                    TimelineStep(
                        id=_step_id(),
                        run_id=run.id,
                        round_num=round_num,
                        kind=StepKind.PR_SYNC,
                        status=StepStatus.PASSED if resolved_pr.mergeable else StepStatus.FAILED,
                        summary=f"Synchronized PR #{resolved_pr.number} at {head_sha[:8]}",
                        diff_excerpt=_excerpt(diff_text),
                        finished_at=utc_now_iso(),
                    )
                )

            assert resolved_pr is not None
            run = self.store.update_run(
                run.model_copy(
                    update={
                        "head_sha": head_sha,
                        "pr_number": resolved_pr.number,
                        "pr_url": resolved_pr.url,
                        "pr_approved": resolved_pr.approved,
                    }
                )
            )
            if not resolved_pr.mergeable:
                return self._pause_converge_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=(
                        f"PR #{resolved_pr.number} has a Git merge conflict with "
                        f"{spec.target_branch}."
                    ),
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    envelope=resolved_envelope,
                    spec_sha=current_spec_sha,
                )

            # 3. Authoritative 0-Lessons Convergent Review (using converge_review_runner)
            run = self._set_run_phase(run, RunPhase.IN_REVIEW)
            review_step = self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=round_num,
                    kind=StepKind.REVIEW,
                    status=StepStatus.RUNNING,
                    summary=f"Dispatching Converge Independent Reviewer (round {round_num})",
                    lessons_injected=[],
                )
            )
            try:
                review_res = self._run_convergent_review(
                    run_id=run.id,
                    spec=spec,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    round_num=round_num,
                    diff_text=diff_text,
                    changed_files=boundary.changed_files,
                    prev_head_sha=prev_head_sha,
                    prior_findings=frozen_ledger,
                    runner=self.converge_review_runner,
                )
            except Exception as exc:
                self.store.update_step(
                    review_step.model_copy(
                        update={
                            "status": StepStatus.FAILED,
                            "summary": f"Converge independent review failed: {exc}",
                            "finished_at": utc_now_iso(),
                        }
                    )
                )
                return self._pause_converge_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=f"Converge independent review failed: {exc}",
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    envelope=resolved_envelope,
                    spec_sha=current_spec_sha,
                )

            self.store.add_findings(review_res.findings)
            self.host.post_comment(
                pr_number=resolved_pr.number,
                body=f"[Converge Round {round_num} Independent Review] {review_res.summary}",
            )
            self.store.update_step(
                review_step.model_copy(
                    update={
                        "status": StepStatus.PASSED if review_res.passed else StepStatus.FAILED,
                        "summary": review_res.summary,
                        "duration_ms": review_res.duration_ms,
                        "output_excerpt": _excerpt(review_res.output_log),
                        "lessons_injected": [],
                        "finished_at": utc_now_iso(),
                    }
                )
            )
            run = self.store.update_run(
                run.model_copy(update={"review_ms": run.review_ms + review_res.duration_ms})
            )

            blocking = build_issue_ledger(review_res.findings)
            prev_head_sha = head_sha
            frozen_ledger = blocking
            round_blocking_counts.append(len(blocking))
            round_fingerprints.append({normalize_finding_fingerprint(item) for item in blocking})

            if not review_res.passed:
                if self.config.review_policy.enforce_monotonic_convergence:
                    converging, convergence_reason = evaluate_convergence_progress(
                        round_blocking_counts,
                        round_fingerprints,
                        max_stagnant_rounds=self.config.review_policy.max_stagnant_rounds,
                    )
                    if not converging:
                        return self._pause_converge_needs_human(
                            spec=spec,
                            run=run,
                            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                            reason=convergence_reason,
                            suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                            envelope=resolved_envelope,
                            spec_sha=current_spec_sha,
                        )
                if round_num >= self.config.max_autofix_rounds:
                    titles = ", ".join(item.title for item in blocking[:3])
                    return self._pause_converge_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=(
                            f"Converge circuit breaker tripped after {round_num} autofix "
                            f"round(s); unresolved review findings: {titles}"
                        ),
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        envelope=resolved_envelope,
                        spec_sha=current_spec_sha,
                    )
                round_num += 1
                merged_lessons = list(
                    dict.fromkeys([*run.lessons_used, *(lesson.id for lesson in active_lessons)])
                )
                run = self.store.update_run(run.model_copy(update={"lessons_used": merged_lessons}))
                run, ok, _fix_err = self._execute_autofix_round(
                    spec=spec,
                    run=run,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    round_num=round_num,
                    active_lessons=active_lessons,
                    prior_findings=blocking,
                    verify_failure_output="",
                    runner=self.converge_runner,
                )
                if not ok:
                    self._publish_converge_needs_human_envelope(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=run.status_reason,
                        envelope=resolved_envelope,
                        spec_sha=current_spec_sha,
                    )
                    return run
                continue

            # 4. Authoritative Converge Verification + Host CI Check Rollup
            run = self._set_run_phase(run, RunPhase.VERIFYING)
            recheck = self.check_worktree_paths(spec, worktree_path, base_sha=base_sha)
            if not recheck.passed:
                return self._pause_converge_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                    reason=recheck.reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    envelope=resolved_envelope,
                    spec_sha=current_spec_sha,
                )

            verify_step = self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=round_num,
                    kind=StepKind.VERIFY,
                    status=StepStatus.RUNNING,
                    summary=f"Executing converge verify_cmd: {expected_verify_cmd}",
                )
            )
            cmd_res = self.verify_worktree(
                spec,
                worktree_path,
                stage="converge",
                verify_cmd=expected_verify_cmd,
            )
            refreshed_pr = (
                self.host.get_pull_request(branch_name=branch_name, pr_number=resolved_pr.number)
                or resolved_pr
            )
            verify_ok = (
                cmd_res.succeeded
                and refreshed_pr.checks_status != CheckStatus.FAILED
                and refreshed_pr.mergeable
            )
            checks_val = refreshed_pr.checks_status.value
            verify_summary = (
                f"Converge verification passed ({expected_verify_cmd}) and host checks {checks_val}"
                if verify_ok
                else f"Converge verification failed (exit={cmd_res.exit_code}, checks={checks_val})"
            )
            self.store.update_step(
                verify_step.model_copy(
                    update={
                        "status": StepStatus.PASSED if verify_ok else StepStatus.FAILED,
                        "summary": verify_summary,
                        "duration_ms": cmd_res.duration_ms,
                        "output_excerpt": _excerpt(cmd_res.combined_output),
                        "finished_at": utc_now_iso(),
                    }
                )
            )
            run = self.store.update_run(
                run.model_copy(
                    update={
                        "verify_ms": run.verify_ms + cmd_res.duration_ms,
                        "pr_approved": refreshed_pr.approved,
                    }
                )
            )

            if not refreshed_pr.mergeable:
                return self._pause_converge_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=(
                        f"PR #{refreshed_pr.number} has merge conflicts with {spec.target_branch}."
                    ),
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    envelope=resolved_envelope,
                    spec_sha=current_spec_sha,
                )

            if not verify_ok:
                failure_log = cmd_res.combined_output or refreshed_pr.checks_summary
                if round_num >= self.config.max_autofix_rounds:
                    return self._pause_converge_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=(
                            f"Converge circuit breaker tripped: verification failed after "
                            f"{round_num} autofix round(s) ({expected_verify_cmd})."
                        ),
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        envelope=resolved_envelope,
                        spec_sha=current_spec_sha,
                        error_excerpt=_excerpt(failure_log),
                    )
                round_num += 1
                merged_lessons = list(
                    dict.fromkeys([*run.lessons_used, *(lesson.id for lesson in active_lessons)])
                )
                run = self.store.update_run(run.model_copy(update={"lessons_used": merged_lessons}))
                run, ok, _fix_err = self._execute_autofix_round(
                    spec=spec,
                    run=run,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    round_num=round_num,
                    active_lessons=active_lessons,
                    prior_findings=[],
                    verify_failure_output=failure_log,
                    runner=self.converge_runner,
                )
                if not ok:
                    self._publish_converge_needs_human_envelope(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=run.status_reason,
                        envelope=resolved_envelope,
                        spec_sha=current_spec_sha,
                    )
                    return run
                continue

            # 5. All checks & authoritative review green -> approval gate or merge
            if not self._is_pr_ready_to_merge(spec.target_branch, refreshed_pr):
                return self._pause_awaiting_pr_approval(
                    spec=spec,
                    run=run,
                    pr=refreshed_pr,
                    envelope=resolved_envelope,
                    spec_sha=current_spec_sha,
                )

            return self._complete_merge(spec, run, refreshed_pr)

    # ------------------------------------------------------------------
    # Promotion Spec Execution State Machine
    # ------------------------------------------------------------------

    def execute_promotion(self, spec: SpecContract) -> RunRecord:
        """Promote `spec.promote_from` -> `spec.target_branch` with aggregate audit & review."""
        if not spec.promote_from:
            raise ValueError(f"Spec {spec.id} is not a Promotion Spec (promote_from is unset)")

        source_branch = spec.promote_from
        target_branch = spec.target_branch
        original_spec_raw = self.spec_store.resolve_spec_path(spec).read_text(encoding="utf-8")
        run_id = self.store.next_run_id()
        max_rounds = self.config.max_autofix_rounds if self.config.promotion_autofix else 0

        self.sync_specs()

        run = RunRecord(
            id=run_id,
            spec_id=spec.id,
            phase=RunPhase.VERIFYING,
            stage=RunStage.CONVERGE,
            branch_name=source_branch,
            target_branch=target_branch,
            max_autofix_rounds=max_rounds,
            executor_host=self.config.resolved_host_id(),
            lessons_used=[],
        )
        self.store.create_run(run)
        self.store.append_event(
            "run.started",
            (f"Started promotion run {run.id} for {spec.id} ({source_branch} -> {target_branch})."),
            spec_id=spec.id,
            run_id=run.id,
            payload={"branch": source_branch, "target_branch": target_branch, "promotion": True},
        )

        # 1. Fetch latest remote branches & check branch mergeability before opening PR
        if not (isinstance(self.host, LocalGitAdapter) and not self._handoff_enabled()):
            try:
                self._fetch_origin_branches([target_branch, source_branch])
            except WorkspaceError as exc:
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=str(exc),
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                )

        try:
            mergeable, conflict_files, commits_ahead = self.sandbox.check_branch_mergeability(
                source_branch, target_branch
            )
        except WorkspaceError as exc:
            return self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=str(exc),
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
            )

        if commits_ahead == 0:
            return self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=(
                    f"Promotion branch {source_branch!r} has 0 commits ahead of "
                    f"{target_branch!r}; nothing to promote."
                ),
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
            )

        if not mergeable:
            files_text = ", ".join(conflict_files) if conflict_files else "(unresolved conflicts)"
            conflict_reason = (
                f"Promotion branch {source_branch!r} has merge conflicts with "
                f"{target_branch!r} in: {files_text}"
            )
            self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=0,
                    kind=StepKind.PR_SYNC,
                    status=StepStatus.FAILED,
                    summary=conflict_reason,
                    finished_at=utc_now_iso(),
                )
            )
            return self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=conflict_reason,
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
            )

        # 2. Prepare non-destructive promotion worktree checking out existing source_branch
        try:
            worktree_path, merge_base_sha, head_sha = self.sandbox.prepare_promotion_worktree(
                spec.id, source_branch, target_branch
            )
        except WorkspaceError as exc:
            return self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=str(exc),
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
            )

        run = self.store.update_run(
            run.model_copy(
                update={
                    "worktree_path": str(worktree_path),
                    "base_sha": merge_base_sha,
                    "head_sha": head_sha,
                }
            )
        )

        # 3. Compute Aggregate Path Boundary Envelope & Promotion PR rollup body
        all_specs = self.spec_store.list_specs(include_archived=True)
        merged_members = sorted(
            (
                item
                for item in all_specs
                if item.id != spec.id
                and item.target_branch == source_branch
                and item.status == SpecStatus.MERGED
            ),
            key=lambda item: item.id,
        )
        envelope_spec = self._build_promotion_envelope(spec, merged_members)
        active_lessons = self._lesson_provider(envelope_spec)
        lesson_ids = [lesson.id for lesson in active_lessons]
        pr_body = self._render_promotion_pr_body(spec, merged_members)

        # 4. Bounded Review -> Auto-Fix -> Verify convergence loop on promote_from
        round_num = 0
        prev_head_sha: str | None = None
        frozen_ledger: list[ReviewFinding] = []
        round_blocking_counts: list[int] = []
        round_fingerprints: list[set[str]] = []
        while True:
            self._enforce_spec_immutability(spec, original_spec_raw)

            # Aggregate zero-trust path boundary audit BEFORE opening PR / pushing autofix
            boundary = self.sandbox.check_path_boundaries(
                worktree_path, merge_base_sha, envelope_spec
            )
            path_step_status = StepStatus.PASSED if boundary.passed else StepStatus.FAILED
            self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=round_num,
                    kind=StepKind.PATH_CHECK,
                    status=path_step_status,
                    summary=(
                        f"Aggregate path check clean ({len(boundary.changed_files)} file(s))"
                        if boundary.passed
                        else boundary.reason
                    ),
                    finished_at=utc_now_iso(),
                )
            )
            run = self.store.update_run(
                run.model_copy(update={"changed_files": boundary.changed_files})
            )
            if not boundary.passed:
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                    reason=boundary.reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                )

            # Optional base_sync_strategy == merge_base: merge target_branch into promote_from
            if round_num == 0 and spec.base_sync_strategy == BaseSyncStrategy.MERGE_BASE:
                sync_ok, new_base_sha, new_head_sha = self.sandbox.merge_target_into_worktree(
                    worktree_path, target_branch
                )
                if not sync_ok:
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=(
                            f"Failed to merge {target_branch!r} into {source_branch!r} "
                            "during base_sync_strategy=merge_base."
                        ),
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    )
                if new_head_sha != head_sha or new_base_sha != merge_base_sha:
                    merge_base_sha = new_base_sha
                    head_sha = new_head_sha
                    run = self.store.update_run(
                        run.model_copy(
                            update={
                                "base_sha": merge_base_sha,
                                "head_sha": head_sha,
                            }
                        )
                    )
                    boundary = self.sandbox.check_path_boundaries(
                        worktree_path, merge_base_sha, envelope_spec
                    )
                    run = self.store.update_run(
                        run.model_copy(update={"changed_files": boundary.changed_files})
                    )
                    if not boundary.passed:
                        self.store.add_step(
                            TimelineStep(
                                id=_step_id(),
                                run_id=run.id,
                                round_num=round_num,
                                kind=StepKind.PATH_CHECK,
                                status=StepStatus.FAILED,
                                summary=boundary.reason,
                                finished_at=utc_now_iso(),
                            )
                        )
                        return self._pause_needs_human(
                            spec=spec,
                            run=run,
                            gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                            reason=boundary.reason,
                            suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        )

            # Commit autofix edits (round > 0) and open/update ONE consolidated Promotion PR
            if round_num > 0:
                commit_msg = (
                    f"fix: address promotion review and verification feedback (round {round_num})"
                )
                head_sha = self.sandbox.commit_all(worktree_path, commit_msg)
            else:
                head_sha = self.sandbox.get_head_sha(worktree_path)

            diff_text = self.sandbox.get_diff(worktree_path, merge_base_sha)
            try:
                pr = self.host.ensure_pull_request(
                    spec=spec,
                    branch_name=source_branch,
                    target_branch=target_branch,
                    head_sha=head_sha,
                    body=pr_body,
                    force_push=False,
                )
            except Exception as exc:
                self.store.add_step(
                    TimelineStep(
                        id=_step_id(),
                        run_id=run.id,
                        round_num=round_num,
                        kind=StepKind.PR_SYNC,
                        status=StepStatus.FAILED,
                        summary=f"Failed to synchronize Promotion PR: {exc}",
                        finished_at=utc_now_iso(),
                    )
                )
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=f"Failed to synchronize Promotion PR: {exc}",
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                )
            self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=round_num,
                    kind=StepKind.PR_SYNC,
                    status=StepStatus.PASSED if pr.mergeable else StepStatus.FAILED,
                    summary=f"Synchronized Promotion PR #{pr.number} at {head_sha[:8]}",
                    diff_excerpt=_excerpt(diff_text),
                    finished_at=utc_now_iso(),
                )
            )
            run = self.store.update_run(
                run.model_copy(
                    update={
                        "head_sha": head_sha,
                        "pr_number": pr.number,
                        "pr_url": pr.url,
                        "pr_approved": pr.approved,
                    }
                )
            )
            if not pr.mergeable:
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=(
                        f"Promotion PR #{pr.number} has a Git merge conflict with {target_branch}."
                    ),
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                )

            # Holistic 0-Lessons Independent Review (when integration_review is enabled)
            if spec.integration_review:
                run = self._set_run_phase(run, RunPhase.IN_REVIEW)
                review_step = self.store.add_step(
                    TimelineStep(
                        id=_step_id(),
                        run_id=run.id,
                        round_num=round_num,
                        kind=StepKind.REVIEW,
                        status=StepStatus.RUNNING,
                        summary=f"Dispatching holistic Independent Reviewer (round {round_num})",
                        lessons_injected=[],
                    )
                )
                try:
                    review_res = self._run_convergent_review(
                        run_id=run.id,
                        spec=spec,
                        worktree_path=worktree_path,
                        base_sha=merge_base_sha,
                        head_sha=head_sha,
                        round_num=round_num,
                        diff_text=diff_text,
                        changed_files=boundary.changed_files,
                        prev_head_sha=prev_head_sha,
                        prior_findings=frozen_ledger,
                        runner=self.converge_review_runner,
                    )
                except Exception as exc:
                    self.store.update_step(
                        review_step.model_copy(
                            update={
                                "status": StepStatus.FAILED,
                                "summary": f"Holistic independent review failed: {exc}",
                                "finished_at": utc_now_iso(),
                            }
                        )
                    )
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=f"Holistic independent review failed: {exc}",
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    )

                self.store.add_findings(review_res.findings)
                self.host.post_comment(
                    pr_number=pr.number,
                    body=f"[Round {round_num} Holistic Promotion Review] {review_res.summary}",
                )
                self.store.update_step(
                    review_step.model_copy(
                        update={
                            "status": StepStatus.PASSED if review_res.passed else StepStatus.FAILED,
                            "summary": review_res.summary,
                            "duration_ms": review_res.duration_ms,
                            "output_excerpt": _excerpt(review_res.output_log),
                            "lessons_injected": [],
                            "finished_at": utc_now_iso(),
                        }
                    )
                )
                run = self.store.update_run(
                    run.model_copy(update={"review_ms": run.review_ms + review_res.duration_ms})
                )

                blocking = build_issue_ledger(review_res.findings)
                prev_head_sha = head_sha
                frozen_ledger = blocking
                round_blocking_counts.append(len(blocking))
                round_fingerprints.append(
                    {normalize_finding_fingerprint(item) for item in blocking}
                )

                if not review_res.passed:
                    if self.config.review_policy.enforce_monotonic_convergence:
                        converging, convergence_reason = evaluate_convergence_progress(
                            round_blocking_counts,
                            round_fingerprints,
                            max_stagnant_rounds=self.config.review_policy.max_stagnant_rounds,
                        )
                        if not converging:
                            return self._pause_needs_human(
                                spec=spec,
                                run=run,
                                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                                reason=convergence_reason,
                                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                            )
                    if not self.config.promotion_autofix or round_num >= max_rounds:
                        titles = ", ".join(item.title for item in blocking[:3])
                        return self._pause_needs_human(
                            spec=spec,
                            run=run,
                            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                            reason=(
                                f"Promotion circuit breaker tripped after {round_num} autofix "
                                f"round(s); unresolved review findings: {titles}"
                            ),
                            suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        )
                    round_num += 1
                    run = self.store.update_run(run.model_copy(update={"lessons_used": lesson_ids}))
                    run, ok, _fix_err = self._execute_autofix_round(
                        spec=envelope_spec,
                        run=run,
                        worktree_path=worktree_path,
                        base_sha=merge_base_sha,
                        round_num=round_num,
                        active_lessons=active_lessons,
                        prior_findings=blocking,
                        verify_failure_output="",
                        runner=self.converge_runner,
                    )
                    if not ok:
                        return run
                    continue

            # Deterministic Verification (trial_merge vs direct run_verify)
            run = self._set_run_phase(run, RunPhase.VERIFYING)
            recheck = self.sandbox.check_path_boundaries(
                worktree_path, merge_base_sha, envelope_spec
            )
            if not recheck.passed:
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                    reason=recheck.reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                )

            verify_cmd = self._resolve_verify_cmd(spec, stage="converge")
            verify_step = self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=round_num,
                    kind=StepKind.VERIFY,
                    status=StepStatus.RUNNING,
                    summary=(
                        f"Executing promotion verify_cmd ({spec.base_sync_strategy.value}): "
                        f"{verify_cmd}"
                    ),
                )
            )
            if spec.base_sync_strategy == BaseSyncStrategy.TRIAL_MERGE:
                cmd_res = self.sandbox.run_verify_with_trial_merge(
                    worktree_path, target_branch, verify_cmd
                )
            else:
                cmd_res = self.sandbox.run_verify(worktree_path, verify_cmd)

            refreshed_pr = (
                self.host.get_pull_request(branch_name=source_branch, pr_number=pr.number) or pr
            )
            verify_ok = (
                cmd_res.succeeded
                and refreshed_pr.checks_status != CheckStatus.FAILED
                and refreshed_pr.mergeable
            )
            checks_val = refreshed_pr.checks_status.value
            verify_summary = (
                f"Promotion verification passed ({verify_cmd}) and host checks {checks_val}"
                if verify_ok
                else f"Promotion verify failed (exit={cmd_res.exit_code}, checks={checks_val})"
            )
            self.store.update_step(
                verify_step.model_copy(
                    update={
                        "status": StepStatus.PASSED if verify_ok else StepStatus.FAILED,
                        "summary": verify_summary,
                        "duration_ms": cmd_res.duration_ms,
                        "output_excerpt": _excerpt(cmd_res.combined_output),
                        "finished_at": utc_now_iso(),
                    }
                )
            )
            run = self.store.update_run(
                run.model_copy(
                    update={
                        "verify_ms": run.verify_ms + cmd_res.duration_ms,
                        "pr_approved": refreshed_pr.approved,
                    }
                )
            )

            if not refreshed_pr.mergeable:
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=(
                        f"Promotion PR #{refreshed_pr.number} has merge conflicts with "
                        f"{target_branch}."
                    ),
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                )

            if not verify_ok:
                failure_log = cmd_res.combined_output or refreshed_pr.checks_summary
                if not self.config.promotion_autofix or round_num >= max_rounds:
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=(
                            f"Promotion circuit breaker tripped: verification failed after "
                            f"{round_num} autofix round(s) ({verify_cmd})."
                        ),
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    )
                round_num += 1
                run = self.store.update_run(run.model_copy(update={"lessons_used": lesson_ids}))
                run, ok, _fix_err = self._execute_autofix_round(
                    spec=envelope_spec,
                    run=run,
                    worktree_path=worktree_path,
                    base_sha=merge_base_sha,
                    round_num=round_num,
                    active_lessons=active_lessons,
                    prior_findings=[],
                    verify_failure_output=failure_log,
                    runner=self.converge_runner,
                )
                if not ok:
                    return run
                continue

            # Green -> enforce Gate #4 on protected branches (or checks on unprotected)
            if not self._is_pr_ready_to_merge(target_branch, refreshed_pr):
                if self.config.is_protected_branch(target_branch):
                    reason = (
                        f"All promotion checks and holistic review passed; awaiting human PR "
                        f"approval on protected branch {target_branch!r} "
                        f"(PR #{refreshed_pr.number})."
                    )
                    suggested_cli = f"forgecruise pr approve {spec.id}{self._cli_flag}"
                else:
                    reason = (
                        f"Waiting for CI checks to pass on {target_branch!r} "
                        f"(PR #{refreshed_pr.number}, checks={refreshed_pr.checks_status.value})."
                    )
                    suggested_cli = f"forgecruise run once --spec {spec.id}{self._cli_flag}"
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
                    reason=reason,
                    suggested_cli=suggested_cli,
                )

            return self._complete_merge(spec, run, refreshed_pr)

    # ------------------------------------------------------------------
    # Manual Lifecycle Controls (PR Approval, Retry, Abort)
    # ------------------------------------------------------------------

    def approve_pr(self, spec_id: str, *, approver: str = "engineer") -> RunRecord:
        """Record human PR approval for `spec_id` and drive merge if awaiting approval."""
        spec = self.spec_store.get_spec(spec_id)
        run = self.store.get_latest_run_for_spec(spec.id)
        if run is None or run.pr_number is None:
            raise ValueError(f"Spec {spec.id} does not have an open Pull Request to approve")

        pr = self.host.approve_pull_request(pr_number=run.pr_number, approver=approver)
        run = self.store.update_run(run.model_copy(update={"pr_approved": pr.approved}))
        self.store.append_event(
            "pr.approved",
            f"PR #{pr.number} for {spec.id} approved by {approver}.",
            spec_id=spec.id,
            run_id=run.id,
        )

        if (
            run.phase == RunPhase.NEEDS_HUMAN
            and run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
            and pr.state == PullRequestState.OPEN
            and pr.approved
            and pr.checks_status == CheckStatus.PASSED
            and pr.mergeable
            and not (run.head_sha and pr.head_sha and pr.head_sha != run.head_sha)
        ):
            return self._complete_merge(spec, run, pr)
        return run

    def retry_spec(self, spec_id: str) -> SpecContract:
        """Reset a `needs_human` Spec back to `ready` and abort the paused run."""
        spec = self.spec_store.get_spec(spec_id)
        latest = self.store.get_latest_run_for_spec(spec.id)
        if latest is not None and latest.phase == RunPhase.NEEDS_HUMAN:
            if latest.worktree_path:
                self.sandbox.cleanup_worktree(Path(latest.worktree_path))
            self.store.update_run(
                latest.model_copy(
                    update={
                        "phase": RunPhase.ABORTED,
                        "status_reason": "Superseded by human retry.",
                        "finished_at": utc_now_iso(),
                    }
                )
            )
        self._safe_clear_handoff(spec.id)
        updated_spec = (
            self.spec_store.set_status(spec.id, SpecStatus.READY)
            if spec.status != SpecStatus.READY
            else spec
        )
        self.sync_specs()
        self.store.append_event(
            "spec.retried",
            f"Reset {spec.id} to ready for retry.",
            spec_id=spec.id,
        )
        return updated_spec

    def abort_spec(self, spec_id: str) -> SpecContract:
        """Abort any in-flight or paused run for `spec_id` and return Spec to `closed`."""
        spec = self.spec_store.get_spec(spec_id)
        latest = self.store.get_latest_run_for_spec(spec.id)
        if latest is not None and latest.phase not in {RunPhase.MERGED, RunPhase.ABORTED}:
            if latest.worktree_path:
                self.sandbox.cleanup_worktree(Path(latest.worktree_path))
            self.store.update_run(
                latest.model_copy(
                    update={
                        "phase": RunPhase.ABORTED,
                        "status_reason": "Aborted by engineer.",
                        "finished_at": utc_now_iso(),
                    }
                )
            )
        self._safe_clear_handoff(spec.id)
        updated_spec = self.spec_store.set_status(spec.id, SpecStatus.CLOSED)
        self.sync_specs()
        self.store.append_event(
            "run.aborted",
            f"Aborted execution and closed {spec.id}.",
            spec_id=spec.id,
            run_id=latest.id if latest else None,
        )
        return updated_spec

    # ------------------------------------------------------------------
    # Internal State Transition Helpers
    # ------------------------------------------------------------------

    def _is_pr_ready_to_merge(self, target_branch: str, pr: PullRequestInfo) -> bool:
        if not pr.mergeable:
            return False
        if self.config.is_protected_branch(target_branch):
            return pr.approved and pr.checks_status == CheckStatus.PASSED
        if self.config.require_checks_on_unprotected:
            return pr.checks_status == CheckStatus.PASSED
        return pr.checks_status != CheckStatus.FAILED

    @staticmethod
    def _resolve_effective_base(spec: SpecContract, all_specs: list[SpecContract]) -> str | None:
        if spec.base_branch:
            return spec.base_branch
        for other in all_specs:
            if (
                other.is_promotion
                and other.promote_from == spec.target_branch
                and not other.archived
                and other.status not in {SpecStatus.MERGED, SpecStatus.CLOSED}
            ):
                return other.target_branch
        return None

    @staticmethod
    def _resolve_branch_parent(spec: SpecContract, all_specs: list[SpecContract]) -> str | None:
        for other in all_specs:
            if other.status == SpecStatus.CLOSED:
                continue
            if other.target_branch == spec.target_branch and other.base_branch:
                return other.base_branch
        # Prefer active (non-archived, non-merged) Promotion Specs before historical archived ones
        for other in all_specs:
            if (
                other.is_promotion
                and other.promote_from == spec.target_branch
                and not other.archived
                and other.status not in {SpecStatus.MERGED, SpecStatus.CLOSED}
            ):
                return other.target_branch
        for other in all_specs:
            if other.status == SpecStatus.CLOSED:
                continue
            if other.is_promotion and other.promote_from == spec.target_branch:
                return other.target_branch
        return None

    def _is_promotion_drained(self, spec: SpecContract, all_specs: list[SpecContract]) -> bool:
        if not spec.promote_from:
            return False
        source_branch = spec.promote_from
        member_specs = [
            other
            for other in all_specs
            if other.id != spec.id
            and other.target_branch == source_branch
            and other.status != SpecStatus.CLOSED
        ]
        if spec.wait_for_branch_specs and any(
            member.status != SpecStatus.MERGED for member in member_specs
        ):
            return False

        merged_members = [member for member in member_specs if member.status == SpecStatus.MERGED]
        if merged_members:
            return True

        if self.sandbox.branch_exists(source_branch) and self.sandbox.branch_exists(
            spec.target_branch
        ):
            try:
                _mergeable, _conflicts, commits_ahead = self.sandbox.check_branch_mergeability(
                    source_branch, spec.target_branch
                )
            except WorkspaceError:
                return False
            return commits_ahead > 0
        return False

    @staticmethod
    def _build_promotion_envelope(
        spec: SpecContract, merged_members: list[SpecContract]
    ) -> SpecContract:
        envelope_specs = [*merged_members, spec]
        if merged_members and any(not member.allowed_paths for member in merged_members):
            aggregate_allowed: list[str] = []
        else:
            aggregate_allowed = sorted(
                {path for item in envelope_specs for path in item.allowed_paths}
            )
        aggregate_authorized_protected = sorted(
            {path for item in envelope_specs for path in item.authorized_protected_paths}
        )
        return spec.model_copy(
            update={
                "allowed_paths": aggregate_allowed,
                "authorized_protected_paths": aggregate_authorized_protected,
            }
        )

    def _render_promotion_pr_body(
        self, spec: SpecContract, merged_members: list[SpecContract]
    ) -> str:
        header = (
            f"Consolidated Promotion Pull Request for **{spec.id}**: "
            f"`{spec.promote_from}` -> `{spec.target_branch}`."
        )
        if not merged_members:
            return (
                f"{header}\n\n"
                f"_No merged member Specs recorded; promoting commits directly from "
                f"`{spec.promote_from}`._"
            )

        lines = [
            header,
            "",
            f"### Included Specs ({len(merged_members)})",
            "",
            "| Spec | Title | Owner | Sub-PR | Merge SHA |",
            "| --- | --- | --- | --- | --- |",
        ]
        for member in merged_members:
            merged_runs = self.store.list_runs(spec_id=member.id, phases=[RunPhase.MERGED])
            m_run = merged_runs[0] if merged_runs else self.store.get_latest_run_for_spec(member.id)
            owner = member.owner or "-"
            sub_pr = f"#{m_run.pr_number}" if m_run and m_run.pr_number is not None else "-"
            merge_sha = f"`{m_run.merge_sha[:8]}`" if m_run and m_run.merge_sha else "-"
            safe_title = member.title.replace("|", "\\|")
            lines.append(f"| `{member.id}` | {safe_title} | {owner} | {sub_pr} | {merge_sha} |")
        return "\n".join(lines)

    def _resolve_merge_strategy(self, spec: SpecContract) -> MergeStrategy:
        if spec.merge_strategy is not None:
            return spec.merge_strategy
        if spec.is_promotion:
            return self.config.default_promotion_merge_strategy
        return self.config.default_merge_strategy

    def _enforce_spec_immutability(self, spec: SpecContract, original_raw: str) -> None:
        spec_path = self.spec_store.resolve_spec_path(spec)
        if not spec_path.is_file():
            return
        current = self.spec_store.get_spec(spec.id)
        if (
            current.allowed_paths != spec.allowed_paths
            or current.authorized_protected_paths != spec.authorized_protected_paths
        ):
            spec_path.write_text(original_raw, encoding="utf-8")

    def _resolve_review_orchestrator(self, runner: AgentRunner | None = None) -> ReviewOrchestrator:
        effective_runner = runner or self.review_runner
        if effective_runner is self.review_orchestrator.runner:
            return self.review_orchestrator
        return ReviewOrchestrator(
            sandbox=self.sandbox,
            runner=effective_runner,
            skeptic_verifier_runner=self.skeptic_verifier_runner,
            policy=self.config.review_policy,
        )

    def _run_convergent_review(
        self,
        *,
        run_id: str,
        spec: SpecContract,
        worktree_path: Path,
        base_sha: str,
        head_sha: str,
        round_num: int,
        diff_text: str,
        changed_files: list[str],
        prev_head_sha: str | None = None,
        prior_findings: list[ReviewFinding] | None = None,
        runner: AgentRunner | None = None,
    ) -> ReviewResult:
        """Delegate a 0-Lessons review round to `ReviewOrchestrator`."""
        orchestrator = self._resolve_review_orchestrator(runner)
        result = orchestrator.execute_review(
            run_id=run_id,
            spec=spec,
            worktree_path=worktree_path,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=round_num,
            diff_text=diff_text,
            changed_files=changed_files,
            prev_head_sha=prev_head_sha,
            prior_findings=prior_findings,
        )
        if result.verdicts or any(
            item.disposition == FindingDisposition.REFUTED_BY_VERIFIER for item in result.findings
        ):
            finding_ids = {item.id for item in result.findings}
            matched_verdicts = [v for v in result.verdicts if v.finding_id in finding_ids]
            refuted_count = sum(
                1
                for item in result.findings
                if item.disposition == FindingDisposition.REFUTED_BY_VERIFIER
            )
            confirmed_count = sum(1 for v in matched_verdicts if v.confirmed)
            self.store.append_event(
                "review.skeptic_verified",
                (
                    f"Skeptic Verifier audited round {round_num} findings for {spec.id}: "
                    f"{confirmed_count} confirmed, {refuted_count} refuted."
                ),
                spec_id=spec.id,
                run_id=run_id,
                payload={
                    "round": round_num,
                    "confirmed": confirmed_count,
                    "refuted": refuted_count,
                    "verdicts_total": len(result.verdicts),
                },
            )
        return result

    def _set_run_phase(self, run: RunRecord, phase: RunPhase) -> RunRecord:
        updated = self.store.update_run(run.model_copy(update={"phase": phase}))
        self.store.append_event(
            "run.phase_changed",
            f"Run {run.id} ({run.spec_id}) entered phase {phase.value}.",
            spec_id=run.spec_id,
            run_id=run.id,
            payload={"phase": phase.value},
        )
        return updated

    def _execute_autofix_round(
        self,
        *,
        spec: SpecContract,
        run: RunRecord,
        worktree_path: Path,
        base_sha: str,
        round_num: int,
        active_lessons: list[Lesson],
        prior_findings: list[ReviewFinding],
        verify_failure_output: str,
        runner: AgentRunner | None = None,
    ) -> tuple[RunRecord, bool, str]:
        effective_runner = runner or self.runner
        lesson_ids = [lesson.id for lesson in active_lessons]
        run = self.store.update_run(
            run.model_copy(
                update={
                    "phase": RunPhase.AUTO_FIXING,
                    "autofix_round": round_num,
                }
            )
        )
        self.store.append_event(
            "run.phase_changed",
            f"Run {run.id} ({spec.id}) starting Auto-Fix round {round_num}.",
            spec_id=spec.id,
            run_id=run.id,
            payload={"phase": RunPhase.AUTO_FIXING.value, "round": round_num},
        )

        autofix_step = self.store.add_step(
            TimelineStep(
                id=_step_id(),
                run_id=run.id,
                round_num=round_num,
                kind=StepKind.AUTOFIX,
                status=StepStatus.RUNNING,
                summary=f"Running Auto-Fix round {round_num}",
                lessons_injected=lesson_ids,
            )
        )
        try:
            fix_res = effective_runner.run_coding(
                CodingRequest(
                    run_id=run.id,
                    spec=spec,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    round_num=round_num,
                    is_autofix=True,
                    prior_findings=prior_findings,
                    verify_failure_output=verify_failure_output,
                    session_ref=run.coding_session_ref,
                ),
                active_lessons,
            )
        except Exception as exc:
            err_text = str(exc)
            self.store.update_step(
                autofix_step.model_copy(
                    update={
                        "status": StepStatus.FAILED,
                        "summary": f"Auto-Fix round {round_num} failed: {exc}",
                        "finished_at": utc_now_iso(),
                    }
                )
            )
            paused = self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=f"Auto-Fix round {round_num} failed: {exc}",
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
            )
            return paused, False, err_text

        self.store.update_step(
            autofix_step.model_copy(
                update={
                    "status": StepStatus.PASSED,
                    "summary": fix_res.summary,
                    "duration_ms": fix_res.duration_ms,
                    "output_excerpt": _excerpt(fix_res.output_log),
                    "finished_at": utc_now_iso(),
                }
            )
        )
        run = self.store.update_run(
            run.model_copy(
                update={
                    "autofix_ms": run.autofix_ms + fix_res.duration_ms,
                    "coding_session_ref": fix_res.session_ref or run.coding_session_ref,
                }
            )
        )
        return run, True, ""

    def _pause_needs_human(
        self,
        *,
        spec: SpecContract,
        run: RunRecord,
        gate: NeedsHumanGate,
        reason: str,
        suggested_cli: str,
    ) -> RunRecord:
        paused = self.store.update_run(
            run.model_copy(
                update={
                    "phase": RunPhase.NEEDS_HUMAN,
                    "needs_human_gate": gate,
                    "status_reason": reason,
                    "suggested_cli": suggested_cli,
                }
            )
        )
        if run.worktree_path:
            self._safe_report_worktree_status(
                Path(run.worktree_path),
                status="needs_human",
                comment=reason,
                needs_attention=True,
            )
        self.sync_specs()
        self.store.append_event(
            "run.needs_human",
            reason,
            spec_id=spec.id,
            run_id=run.id,
            payload={"gate": gate.value, "suggested_cli": suggested_cli},
        )
        return paused

    def _record_external_merge(
        self,
        spec: SpecContract,
        run: RunRecord,
        pr: PullRequestInfo,
    ) -> RunRecord:
        now = utc_now_iso()
        merge_sha = pr.head_sha or run.head_sha or "merged"
        self.store.add_step(
            TimelineStep(
                id=_step_id(),
                run_id=run.id,
                round_num=run.autofix_round,
                kind=StepKind.MERGE,
                status=StepStatus.PASSED,
                summary=f"Observed PR #{pr.number} already merged into {spec.target_branch}",
                started_at=now,
                finished_at=now,
            )
        )
        if run.worktree_path:
            wt = Path(run.worktree_path)
            self._safe_report_worktree_status(
                wt,
                status="completed",
                comment=f"PR #{pr.number} merged into {spec.target_branch}.",
            )
            self.sandbox.cleanup_worktree(wt)
        self.spec_store.archive_spec(spec.id)
        self._safe_clear_handoff(spec.id)
        self._safe_push_archive(spec.id)
        finished = self.store.update_run(
            run.model_copy(
                update={
                    "phase": RunPhase.MERGED,
                    "pr_approved": True,
                    "merge_sha": merge_sha,
                    "needs_human_gate": None,
                    "status_reason": f"PR #{pr.number} merged into {spec.target_branch}.",
                    "suggested_cli": None,
                    "finished_at": now,
                }
            )
        )
        self.sync_specs()
        self.store.append_event(
            "run.merged",
            f"Observed PR #{pr.number} for {spec.id} merged into {spec.target_branch}.",
            spec_id=spec.id,
            run_id=run.id,
            payload={"merge_sha": merge_sha, "pr_number": pr.number},
        )
        return finished

    def _complete_merge(
        self,
        spec: SpecContract,
        run: RunRecord,
        pr: PullRequestInfo,
    ) -> RunRecord:
        run = self._set_run_phase(run, RunPhase.MERGING)
        merge_strategy = self._resolve_merge_strategy(spec)
        merge_step = self.store.add_step(
            TimelineStep(
                id=_step_id(),
                run_id=run.id,
                round_num=run.autofix_round,
                kind=StepKind.MERGE,
                status=StepStatus.RUNNING,
                summary=(
                    f"Merging ({merge_strategy.value}) PR #{pr.number} into {spec.target_branch}"
                ),
            )
        )
        commit_title = f"{spec.kind.value}: {spec.title} ({spec.id})"
        try:
            merge_sha = self.host.merge_pull_request(
                pr_number=pr.number,
                target_branch=spec.target_branch,
                commit_title=commit_title,
                merge_strategy=merge_strategy,
            )
        except Exception as exc:
            self.store.update_step(
                merge_step.model_copy(
                    update={
                        "status": StepStatus.FAILED,
                        "summary": f"Merge failed: {exc}",
                        "finished_at": utc_now_iso(),
                    }
                )
            )
            return self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=f"Failed to {merge_strategy.value}-merge PR #{pr.number}: {exc}",
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
            )

        merged_summary = f"Merged PR #{pr.number} into {spec.target_branch} ({merge_sha[:8]})"
        self.store.update_step(
            merge_step.model_copy(
                update={
                    "status": StepStatus.PASSED,
                    "summary": merged_summary,
                    "finished_at": utc_now_iso(),
                }
            )
        )
        if run.worktree_path:
            wt = Path(run.worktree_path)
            self._safe_report_worktree_status(
                wt,
                status="completed",
                comment=merged_summary,
            )
            self.sandbox.cleanup_worktree(wt)

        self.spec_store.archive_spec(spec.id)
        self._safe_clear_handoff(spec.id)
        self._safe_push_archive(spec.id)
        finished = self.store.update_run(
            run.model_copy(
                update={
                    "phase": RunPhase.MERGED,
                    "merge_sha": merge_sha,
                    "needs_human_gate": None,
                    "status_reason": f"Merged into {spec.target_branch} ({merge_sha[:8]}).",
                    "suggested_cli": None,
                    "finished_at": utc_now_iso(),
                }
            )
        )
        self.sync_specs()
        self.store.append_event(
            "run.merged",
            f"Merged {spec.id} into {spec.target_branch} ({merge_sha[:8]}).",
            spec_id=spec.id,
            run_id=run.id,
            payload={"merge_sha": merge_sha, "pr_number": pr.number},
        )
        return finished

    # ------------------------------------------------------------------
    # Routing, Profile, Sandbox Hook & Handoff Helpers
    # ------------------------------------------------------------------

    def _handoff_enabled(self) -> bool:
        return (
            self.config.handoff_mode == HandoffMode.GIT_STATE and self.handoff_channel is not None
        )

    def _active_run_count(self) -> int:
        transient_phases = [phase for phase in RunPhase if phase.is_transient]
        return sum(
            1
            for run in self.store.list_runs(phases=transient_phases)
            if not (run.stage == RunStage.DISPATCH and run.finished_at is not None)
        )

    def _resolve_effective_owner(self, owner_filter: str | None) -> str | None:
        raw = owner_filter if owner_filter is not None else self.config.owner_filter
        if raw is None:
            return None
        cleaned = raw.strip()
        return cleaned or None

    @staticmethod
    def _matches_spec_filters(
        spec: SpecContract,
        *,
        spec_id: str | None,
        owner_filter: str | None,
    ) -> bool:
        if spec_id and spec.id != spec_id.strip().upper():
            return False
        if owner_filter is None:
            return True
        return spec.owner is not None and spec.owner.strip().lower() == owner_filter.lower()

    def _is_dispatch_mode_allowed(self, spec: SpecContract, worker_role: WorkerRole) -> bool:
        if worker_role == WorkerRole.CONVERGE:
            return False
        if worker_role == WorkerRole.DISPATCH:
            return spec.dispatch_mode in {DispatchMode.LOCAL, DispatchMode.ANY}
        # WorkerRole.ALL
        if self.config.handoff_mode == HandoffMode.GIT_STATE:
            return spec.dispatch_mode in {DispatchMode.SHARED, DispatchMode.ANY}
        return True

    def _read_handoff_envelopes(self, *, pull_first: bool = False) -> dict[str, HandoffEnvelope]:
        if not self._handoff_enabled():
            return {}
        assert self.handoff_channel is not None
        project_filter = None if self.handoff_channel.single_repo else self.project_id
        try:
            envelopes = self.handoff_channel.list_envelopes(
                project_id=project_filter,
                pull_first=pull_first,
            )
        except HandoffError:
            return {}
        return {env.spec_id.upper(): env for env in envelopes}

    def _check_awaiting_approval_item(
        self,
        spec: SpecContract,
        latest: RunRecord | None,
        *,
        all_specs: list[SpecContract] | None = None,
    ) -> _PendingWorkItem | None:
        if (
            latest is None
            or latest.phase != RunPhase.NEEDS_HUMAN
            or latest.needs_human_gate != NeedsHumanGate.AWAITING_PR_APPROVAL
        ):
            return None
        pr = self.host.get_pull_request(
            branch_name=latest.branch_name,
            pr_number=latest.pr_number,
        )
        if pr is None:
            return None
        if pr.state == PullRequestState.MERGED:
            return _PendingWorkItem(
                spec=spec,
                action="record_external_merge",
                stage="converge",
                pr=pr,
                latest_run=latest,
                reason=f"PR #{pr.number} was merged externally.",
            )
        if (
            pr.state == PullRequestState.OPEN
            and latest.head_sha
            and pr.head_sha
            and pr.head_sha != latest.head_sha
        ):
            if spec.is_promotion:
                resolved_specs = (
                    all_specs
                    if all_specs is not None
                    else self.spec_store.list_specs(include_archived=True)
                )
                if not self._is_promotion_drained(spec, resolved_specs):
                    return None
                return _PendingWorkItem(
                    spec=spec,
                    action="promotion_resume",
                    stage="converge",
                    pr=pr,
                    latest_run=latest,
                    reason=f"Promotion PR #{pr.number} head_sha advanced to {pr.head_sha[:8]}.",
                )
            return _PendingWorkItem(
                spec=spec,
                action="converge_resume",
                stage="converge",
                pr=pr,
                latest_run=latest,
                reason=f"PR #{pr.number} head_sha advanced to {pr.head_sha[:8]}.",
            )
        if self._is_pr_ready_to_merge(spec.target_branch, pr):
            return _PendingWorkItem(
                spec=spec,
                action="merge_approved",
                stage="converge",
                pr=pr,
                latest_run=latest,
                reason=f"PR #{pr.number} is approved and ready to merge.",
            )
        return None

    def _check_converge_item(
        self,
        spec: SpecContract,
        latest: RunRecord | None,
        envelope: HandoffEnvelope | None,
        worker_role: WorkerRole,
    ) -> _PendingWorkItem | None:
        if (
            spec.is_promotion
            or spec.archived
            or spec.status
            in {
                SpecStatus.MERGED,
                SpecStatus.CLOSED,
            }
        ):
            return None

        # Skip if actively running locally right now
        if (
            latest is not None
            and latest.phase.is_transient
            and not (latest.stage == RunStage.DISPATCH and latest.finished_at is not None)
        ):
            return None

        # 1. Remote or local `ready_for_converge` handoff envelope
        if envelope is not None and envelope.state == HandoffState.READY_FOR_CONVERGE:
            already_paused_same_head = (
                latest is not None
                and latest.phase == RunPhase.NEEDS_HUMAN
                and latest.stage in {RunStage.CONVERGE, RunStage.FULL}
                and envelope.head_sha is not None
                and latest.head_sha == envelope.head_sha
            )
            if not already_paused_same_head:
                return _PendingWorkItem(
                    spec=spec,
                    action="converge_handoff",
                    stage="converge",
                    envelope=envelope,
                    latest_run=latest,
                    reason=(
                        f"Handoff ready_for_converge from {envelope.executor_host}"
                        if envelope.executor_host
                        else "Handoff ready_for_converge"
                    ),
                )

        # 2. Manual developer push advancing head_sha on a paused PR (circuit breaker / path gate)
        if (
            latest is not None
            and latest.phase == RunPhase.NEEDS_HUMAN
            and latest.pr_number is not None
        ):
            pr = self.host.get_pull_request(
                branch_name=latest.branch_name,
                pr_number=latest.pr_number,
            )
            if pr is not None:
                if pr.state == PullRequestState.MERGED:
                    return _PendingWorkItem(
                        spec=spec,
                        action="record_external_merge",
                        stage="converge",
                        pr=pr,
                        envelope=envelope,
                        latest_run=latest,
                        reason=f"PR #{pr.number} was merged externally.",
                    )
                if (
                    pr.state == PullRequestState.OPEN
                    and pr.head_sha
                    and pr.head_sha != latest.head_sha
                ):
                    return _PendingWorkItem(
                        spec=spec,
                        action="converge_resume",
                        stage="converge",
                        pr=pr,
                        envelope=envelope,
                        latest_run=latest,
                        reason=f"PR #{pr.number} advanced to new head_sha {pr.head_sha[:8]}.",
                    )

        # 3. Remote paused envelope whose open PR advanced to a newer head_sha
        if (
            latest is None
            and envelope is not None
            and envelope.state == HandoffState.NEEDS_HUMAN
            and envelope.pr_number is not None
        ):
            branch_name = envelope.branch_name or f"fc/{spec.id}-{spec.slug}"
            pr = self.host.get_pull_request(
                branch_name=branch_name,
                pr_number=envelope.pr_number,
            )
            if (
                pr is not None
                and pr.state == PullRequestState.OPEN
                and pr.head_sha
                and pr.head_sha != envelope.head_sha
            ):
                return _PendingWorkItem(
                    spec=spec,
                    action="converge_resume",
                    stage="converge",
                    pr=pr,
                    envelope=envelope,
                    latest_run=None,
                    reason=f"PR #{pr.number} advanced to new head_sha {pr.head_sha[:8]}.",
                )

        # 4. Discover handed-off open PR when fc/state envelope is absent
        is_completed_local_dispatch = (
            latest is not None
            and latest.stage == RunStage.DISPATCH
            and latest.finished_at is not None
            and latest.phase != RunPhase.NEEDS_HUMAN
        )
        if (
            envelope is None
            and spec.status == SpecStatus.READY
            and (
                (worker_role == WorkerRole.CONVERGE and latest is None)
                or is_completed_local_dispatch
            )
        ):
            branch_name = latest.branch_name if latest is not None else f"fc/{spec.id}-{spec.slug}"
            pr = self.host.get_pull_request(
                branch_name=branch_name,
                pr_number=latest.pr_number if latest is not None else None,
            )
            if pr is not None and pr.state == PullRequestState.OPEN:
                return _PendingWorkItem(
                    spec=spec,
                    action="converge_handoff",
                    stage="converge",
                    pr=pr,
                    envelope=None,
                    latest_run=latest,
                    reason=f"Discovered open PR #{pr.number} for {spec.id}.",
                )

        return None

    def _check_promotion_item(
        self,
        spec: SpecContract,
        latest: RunRecord | None,
        specs: list[SpecContract],
        by_id: dict[str, SpecContract],
        *,
        enforce_spec_review_mutation: bool,
    ) -> _PendingWorkItem | None:
        if not spec.is_promotion or spec.archived or spec.status != SpecStatus.READY:
            return None
        if latest is not None and (
            latest.phase.is_transient or latest.phase == RunPhase.NEEDS_HUMAN
        ):
            return None
        if spec.spec_review and not spec.spec_approved:
            if enforce_spec_review_mutation:
                self.spec_store.set_status(spec.id, SpecStatus.REVIEW_REQUIRED)
                self.sync_specs()
                self.store.append_event(
                    "spec.review_required",
                    f"Spec {spec.id} requires human spec approval before execution.",
                    spec_id=spec.id,
                )
            return None
        deps_merged = all(
            dep_id in by_id and by_id[dep_id].status == SpecStatus.MERGED
            for dep_id in spec.depends_on
        )
        if not deps_merged:
            return None
        if not self._is_promotion_drained(spec, specs):
            return None
        return _PendingWorkItem(
            spec=spec,
            action="promotion",
            stage="converge",
            latest_run=latest,
            reason=f"Promotion branch {spec.promote_from!r} drained and ready.",
        )

    def _check_dispatch_item(
        self,
        spec: SpecContract,
        latest: RunRecord | None,
        envelope: HandoffEnvelope | None,
        by_id: dict[str, SpecContract],
        worker_role: WorkerRole,
        *,
        enforce_spec_review_mutation: bool,
    ) -> _PendingWorkItem | None:
        if spec.is_promotion or spec.archived or spec.status != SpecStatus.READY:
            return None
        if not self._is_dispatch_mode_allowed(spec, worker_role):
            return None
        if latest is not None and (
            latest.phase.is_transient or latest.phase == RunPhase.NEEDS_HUMAN
        ):
            return None
        if envelope is not None and (
            envelope.state in _ACTIVE_HANDOFF_STATES or envelope.state == HandoffState.NEEDS_HUMAN
        ):
            return None
        if spec.spec_review and not spec.spec_approved:
            if enforce_spec_review_mutation:
                self.spec_store.set_status(spec.id, SpecStatus.REVIEW_REQUIRED)
                self.sync_specs()
                self.store.append_event(
                    "spec.review_required",
                    f"Spec {spec.id} requires human spec approval before execution.",
                    spec_id=spec.id,
                )
            return None
        deps_merged = all(
            dep_id in by_id and by_id[dep_id].status == SpecStatus.MERGED
            for dep_id in spec.depends_on
        )
        if not deps_merged:
            return None
        return _PendingWorkItem(
            spec=spec,
            action="dispatch",
            stage="full" if worker_role == WorkerRole.ALL else "dispatch",
            latest_run=latest,
            reason=f"Ready for {worker_role.value} execution.",
        )

    def _collect_pending_work(
        self,
        *,
        specs: list[SpecContract],
        envelopes: dict[str, HandoffEnvelope],
        spec_id: str | None,
        worker_role: WorkerRole,
        owner_filter: str | None,
        enforce_spec_review_mutation: bool,
    ) -> list[_PendingWorkItem]:
        by_id = {spec.id: spec for spec in specs}
        items: list[_PendingWorkItem] = []
        seen_ids: set[str] = set()

        if worker_role in {WorkerRole.ALL, WorkerRole.CONVERGE}:
            for spec in specs:
                if not self._matches_spec_filters(spec, spec_id=spec_id, owner_filter=owner_filter):
                    continue
                if spec.archived or spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED}:
                    continue
                latest = self.store.get_latest_run_for_spec(spec.id)
                approval_item = self._check_awaiting_approval_item(spec, latest, all_specs=specs)
                if approval_item is not None:
                    items.append(approval_item)
                    seen_ids.add(spec.id)

        available_slots = max(0, self.config.max_concurrent_runs - self._active_run_count())
        if available_slots <= 0 and spec_id is None:
            return items

        if worker_role in {WorkerRole.ALL, WorkerRole.CONVERGE}:
            for spec in specs:
                if spec.id in seen_ids:
                    continue
                if not self._matches_spec_filters(spec, spec_id=spec_id, owner_filter=owner_filter):
                    continue
                latest = self.store.get_latest_run_for_spec(spec.id)
                if spec.is_promotion:
                    promo_item = self._check_promotion_item(
                        spec,
                        latest,
                        specs,
                        by_id,
                        enforce_spec_review_mutation=enforce_spec_review_mutation,
                    )
                    if promo_item is not None:
                        items.append(promo_item)
                        seen_ids.add(spec.id)
                else:
                    conv_item = self._check_converge_item(
                        spec, latest, envelopes.get(spec.id), worker_role
                    )
                    if conv_item is not None:
                        items.append(conv_item)
                        seen_ids.add(spec.id)

        if worker_role in {WorkerRole.ALL, WorkerRole.DISPATCH}:
            for spec in specs:
                if spec.id in seen_ids:
                    continue
                if not self._matches_spec_filters(spec, spec_id=spec_id, owner_filter=owner_filter):
                    continue
                latest = self.store.get_latest_run_for_spec(spec.id)
                disp_item = self._check_dispatch_item(
                    spec,
                    latest,
                    envelopes.get(spec.id),
                    by_id,
                    worker_role,
                    enforce_spec_review_mutation=enforce_spec_review_mutation,
                )
                if disp_item is not None:
                    items.append(disp_item)
                    seen_ids.add(spec.id)

        return items

    def _supersede_run_for_new_head(self, run: RunRecord, new_head_sha: str) -> None:
        if run.worktree_path:
            self.sandbox.cleanup_worktree(Path(run.worktree_path))
        self.store.update_run(
            run.model_copy(
                update={
                    "phase": RunPhase.ABORTED,
                    "status_reason": (
                        f"Superseded by manual commit {new_head_sha[:8]} on {run.branch_name}."
                    ),
                    "finished_at": utc_now_iso(),
                }
            )
        )
        self.store.append_event(
            "run.resumed_from_push",
            (
                f"Detected new commit {new_head_sha[:8]} on {run.branch_name} for {run.spec_id}; "
                "resuming Converge."
            ),
            spec_id=run.spec_id,
            run_id=run.id,
            payload={"old_head_sha": run.head_sha, "new_head_sha": new_head_sha},
        )

    def _resolve_verify_cmd(
        self,
        spec: SpecContract,
        *,
        stage: str = "dispatch",
        verify_cmd: str | None = None,
    ) -> str:
        if verify_cmd is not None and verify_cmd.strip():
            return verify_cmd.strip()
        if stage == "converge":
            return (
                spec.verify_cmd or self.config.converge_verify_cmd or self.config.default_verify_cmd
            )
        return spec.verify_cmd or self.config.dispatch_verify_cmd or self.config.default_verify_cmd

    def _resolve_review_profile(
        self,
        *,
        stage: str = "dispatch",
        runner: AgentRunner | None = None,
    ) -> str:
        effective_runner = runner or (
            self.converge_review_runner if stage == "converge" else self.review_runner
        )
        if stage == "converge" and self.config.converge_runner is not None:
            runner_label = self.config.converge_runner.value
            model_label = (
                self.config.converge_antigravity_model or self.config.antigravity_model or ""
            )
        else:
            runner_label = self.config.runner.value
            model_label = self.config.antigravity_model or ""
            if stage == "converge" and self.config.converge_antigravity_model:
                model_label = self.config.converge_antigravity_model
        policy = self.config.review_policy
        parts = [runner_label]
        if model_label:
            parts.append(model_label)
        parts.append(type(effective_runner).__name__)
        parts.append(policy.scope_policy.value)
        parts.append(f"skeptic={policy.skeptic_verifier_mode}")
        return ":".join(parts)

    @staticmethod
    def _render_spec_pr_body(spec: SpecContract, metadata: PullRequestMetadata) -> str:
        comment = render_pr_metadata_comment(metadata)
        return (
            f"Autonomous Pull Request for **{spec.id}** (`{spec.kind.value}`).\n\n"
            f"Target branch: `{spec.target_branch}`\n\n"
            f"{comment}"
        )

    def _build_pr_metadata(
        self,
        spec: SpecContract,
        *,
        spec_sha: str,
        envelope: HandoffEnvelope | None,
        run: RunRecord,
        review_profile: str,
        verify_profile: str,
    ) -> PullRequestMetadata:
        return PullRequestMetadata(
            spec_id=spec.id,
            spec_sha=spec_sha,
            owner=spec.owner,
            dispatch_host=(
                envelope.executor_host
                if envelope is not None
                else (run.executor_host or self.config.resolved_host_id())
            ),
            dispatch_rounds=envelope.dispatch_rounds if envelope is not None else run.autofix_round,
            coding_ms=envelope.coding_ms if envelope is not None else run.coding_ms,
            lessons_used=list(run.lessons_used),
            review_profile=(
                envelope.review_profile
                if envelope is not None and envelope.review_profile
                else review_profile
            ),
            verify_profile=(
                envelope.verify_profile
                if envelope is not None and envelope.verify_profile
                else verify_profile
            ),
        )

    def _pause_dispatch_failure(
        self,
        *,
        spec: SpecContract,
        run: RunRecord,
        gate: NeedsHumanGate,
        reason: str,
        error_excerpt: str,
        worktree_path: Path | None,
        dispatch_rounds: int,
        spec_sha: str,
    ) -> RunRecord:
        paused = self._pause_needs_human(
            spec=spec,
            run=run,
            gate=gate,
            reason=reason,
            suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
        )
        self._publish_dispatch_failure_envelope(
            spec=spec,
            run=paused,
            gate=gate,
            reason=reason,
            error_excerpt=error_excerpt,
            worktree_path=worktree_path,
            dispatch_rounds=dispatch_rounds,
            spec_sha=spec_sha,
        )
        return paused

    def _publish_dispatch_failure_envelope(
        self,
        *,
        spec: SpecContract,
        run: RunRecord,
        gate: NeedsHumanGate,
        reason: str,
        error_excerpt: str,
        worktree_path: Path | None,
        dispatch_rounds: int,
        spec_sha: str,
    ) -> None:
        if not self._handoff_enabled():
            return
        assert self.handoff_channel is not None
        ade_meta = self._safe_get_worktree_metadata(worktree_path) if worktree_path else {}
        envelope = HandoffEnvelope(
            project_id=self.project_id,
            spec_id=spec.id,
            spec_sha=spec_sha,
            owner=spec.owner,
            executor_host=self.config.resolved_host_id(),
            stage=HandoffStage.DISPATCH,
            state=HandoffState.NEEDS_HUMAN,
            gate=gate,
            reason=reason,
            error_excerpt=error_excerpt,
            branch_name=None,
            pr_number=None,
            pr_url=None,
            head_sha=None,
            dispatch_rounds=dispatch_rounds,
            coding_ms=run.coding_ms + run.autofix_ms,
            local_review_ms=run.review_ms,
            lessons_used=list(run.lessons_used),
            ade_provider=run.ade_provider or ade_meta.get("ade_provider"),
            ade_workspace_ref=run.ade_workspace_ref or ade_meta.get("ade_workspace_ref"),
            ade_session_ref=run.coding_session_ref or ade_meta.get("ade_session_ref"),
        )
        try:
            self.handoff_channel.publish_envelope(envelope)
        except HandoffError as exc:
            self.store.append_event(
                "handoff.publish_failed",
                f"Failed to publish Dispatch failure envelope for {spec.id}: {exc}",
                spec_id=spec.id,
                run_id=run.id,
            )

    def _pause_converge_needs_human(
        self,
        *,
        spec: SpecContract,
        run: RunRecord,
        gate: NeedsHumanGate,
        reason: str,
        suggested_cli: str,
        envelope: HandoffEnvelope | None,
        spec_sha: str,
        error_excerpt: str = "",
    ) -> RunRecord:
        paused = self._pause_needs_human(
            spec=spec,
            run=run,
            gate=gate,
            reason=reason,
            suggested_cli=suggested_cli,
        )
        self._publish_converge_needs_human_envelope(
            spec=spec,
            run=paused,
            gate=gate,
            reason=reason,
            envelope=envelope,
            spec_sha=spec_sha,
            error_excerpt=error_excerpt or reason,
        )
        return paused

    def _pause_awaiting_pr_approval(
        self,
        *,
        spec: SpecContract,
        run: RunRecord,
        pr: PullRequestInfo,
        envelope: HandoffEnvelope | None,
        spec_sha: str,
    ) -> RunRecord:
        if self.config.is_protected_branch(spec.target_branch):
            reason = (
                f"All checks and AI review passed; awaiting human PR approval on "
                f"protected branch {spec.target_branch!r} (PR #{pr.number})."
            )
            suggested_cli = f"forgecruise pr approve {spec.id}{self._cli_flag}"
        else:
            reason = (
                f"Waiting for CI checks to pass on {spec.target_branch!r} "
                f"(PR #{pr.number}, checks={pr.checks_status.value})."
            )
            suggested_cli = f"forgecruise run once --spec {spec.id}{self._cli_flag}"
        return self._pause_converge_needs_human(
            spec=spec,
            run=run,
            gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
            reason=reason,
            suggested_cli=suggested_cli,
            envelope=envelope,
            spec_sha=spec_sha,
            error_excerpt="",
        )

    def _publish_converge_needs_human_envelope(
        self,
        *,
        spec: SpecContract,
        run: RunRecord,
        gate: NeedsHumanGate,
        reason: str,
        envelope: HandoffEnvelope | None,
        spec_sha: str,
        error_excerpt: str = "",
    ) -> None:
        if not self._handoff_enabled():
            return
        assert self.handoff_channel is not None
        out = HandoffEnvelope(
            project_id=self.project_id,
            spec_id=spec.id,
            spec_sha=spec_sha,
            owner=spec.owner,
            executor_host=self.config.resolved_host_id(),
            stage=HandoffStage.CONVERGE,
            state=HandoffState.NEEDS_HUMAN,
            gate=gate,
            reason=reason,
            error_excerpt=error_excerpt,
            branch_name=run.branch_name,
            pr_number=run.pr_number,
            pr_url=run.pr_url,
            head_sha=run.head_sha,
            reviewed_head_sha=envelope.reviewed_head_sha if envelope is not None else None,
            review_profile=envelope.review_profile if envelope is not None else None,
            verify_profile=envelope.verify_profile if envelope is not None else None,
            dispatch_rounds=envelope.dispatch_rounds if envelope is not None else run.autofix_round,
            coding_ms=run.coding_ms,
            local_review_ms=envelope.local_review_ms if envelope is not None else 0,
            lessons_used=list(run.lessons_used),
            ade_provider=run.ade_provider,
            ade_workspace_ref=run.ade_workspace_ref,
            ade_session_ref=(
                envelope.ade_session_ref if envelope is not None else run.coding_session_ref
            ),
        )
        try:
            self.handoff_channel.publish_envelope(out)
        except HandoffError as exc:
            self.store.append_event(
                "handoff.publish_failed",
                f"Failed to publish Converge needs_human envelope for {spec.id}: {exc}",
                spec_id=spec.id,
                run_id=run.id,
            )

    def _safe_clear_handoff(self, spec_id: str) -> None:
        if not self._handoff_enabled():
            return
        assert self.handoff_channel is not None
        try:
            self.handoff_channel.clear_envelope(self.project_id, spec_id)
        except HandoffError as exc:
            self.store.append_event(
                "handoff.clear_failed",
                f"Failed to clear fc/state envelope for {spec_id}: {exc}",
                spec_id=spec_id,
            )

    def _safe_push_archive(self, spec_id: str) -> None:
        if self.control_plane_syncer is None:
            return
        try:
            self.control_plane_syncer.commit_and_push_archive(spec_id)
        except HandoffError as exc:
            self.store.append_event(
                "control_plane.archive_push_failed",
                f"Failed to push archived Spec {spec_id}: {exc}",
                spec_id=spec_id,
            )

    def _safe_get_worktree_metadata(self, worktree_path: Path | None) -> dict[str, str]:
        if worktree_path is None:
            return {}
        try:
            meta = self.sandbox.get_worktree_metadata(worktree_path)
            return dict(meta) if isinstance(meta, dict) else {}
        except Exception:
            return {}

    def _safe_report_worktree_status(
        self,
        worktree_path: Path | None,
        *,
        status: str,
        comment: str = "",
        needs_attention: bool = False,
    ) -> None:
        if worktree_path is None:
            return
        with contextlib.suppress(Exception):
            self.sandbox.report_worktree_status(
                worktree_path,
                status=status,
                comment=comment,
                needs_attention=needs_attention,
            )

    def _safe_attach_worktree_reference(
        self,
        worktree_path: Path | None,
        *,
        url: str,
        kind: str = "pull_request",
    ) -> None:
        if worktree_path is None or not url:
            return
        with contextlib.suppress(Exception):
            self.sandbox.attach_worktree_reference(worktree_path, url=url, kind=kind)

    def _has_origin_remote(self) -> bool:
        git_bin = shutil.which("git") or "/usr/bin/git"
        proc = subprocess.run(
            [git_bin, "-c", "core.hooksPath=/dev/null", "remote", "get-url", "origin"],
            cwd=self.repo_root,
            env=_remote_git_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0 and bool(proc.stdout.strip())

    def _push_branch_to_origin(
        self,
        worktree_path: Path,
        branch_name: str,
        *,
        force: bool = True,
    ) -> None:
        if not self._has_origin_remote():
            return
        git_bin = shutil.which("git") or "/usr/bin/git"
        env = _remote_git_env()
        # Fetch remote branch first so --force-with-lease has fresh tracking info
        if force:
            subprocess.run(
                [
                    git_bin,
                    "-c",
                    "core.hooksPath=/dev/null",
                    "fetch",
                    "origin",
                    f"+refs/heads/{branch_name}:refs/remotes/origin/{branch_name}",
                ],
                cwd=worktree_path,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
        args = [git_bin, "-c", "core.hooksPath=/dev/null", "push"]
        if force:
            args.append("--force-with-lease")
        args.extend(["origin", f"HEAD:refs/heads/{branch_name}"])
        proc = subprocess.run(
            args,
            cwd=worktree_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise WorkspaceError(f"Failed to push branch {branch_name!r} to origin: {detail}")

    def _fetch_origin_branches(self, branches: list[str]) -> None:
        if not self._has_origin_remote():
            return
        git_bin = shutil.which("git") or "/usr/bin/git"
        env = _remote_git_env()
        seen: set[str] = set()
        for branch in branches:
            clean = branch.strip()
            if not clean or clean in seen:
                continue
            seen.add(clean)
            proc = subprocess.run(
                [
                    git_bin,
                    "-c",
                    "core.hooksPath=/dev/null",
                    "fetch",
                    "origin",
                    f"+refs/heads/{clean}:refs/remotes/origin/{clean}",
                ],
                cwd=self.repo_root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
                raise WorkspaceError(f"Failed to fetch branch {clean!r} from origin: {detail}")
