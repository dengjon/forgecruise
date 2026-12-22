"""Autonomous workflow state machine split into Dispatch (Stage 1) and Converge (Stage 2)."""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from forgecruise.config import HandoffMode, PrCreationMode, ProjectConfig, WorkerRole
from forgecruise.handoff import (
    ClaimConflictError,
    ControlPlaneSyncer,
    GitStateChannel,
    HandoffError,
)
from forgecruise.models import (
    BaseSyncStrategy,
    CheckStatus,
    CodingRequest,
    CommandExecutionResult,
    DispatchMode,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    Lesson,
    MergeStrategy,
    NeedsHumanGate,
    PathBoundaryCheck,
    PRMetadata,
    PullRequestInfo,
    PullRequestState,
    ReviewFinding,
    ReviewRequest,
    ReviewResult,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecStatus,
    StepKind,
    StepStatus,
    TimelineStep,
    compute_spec_sha,
    embed_pr_metadata,
    parse_pr_metadata,
    utc_now_iso,
)
from forgecruise.ports import AgentRunner, GitHostAdapter, WorkspaceSandbox
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import WorkspaceError

LessonProvider = Callable[[SpecContract], list[Lesson]]

_BLOCKING_HANDOFF_STATES: frozenset[HandoffState] = frozenset(
    {
        HandoffState.CLAIMING,
        HandoffState.RUNNING,
        HandoffState.READY_FOR_CONVERGE,
        HandoffState.CONVERGING,
        HandoffState.NEEDS_HUMAN,
        HandoffState.MERGED,
    }
)


def _step_id() -> str:
    return f"step-{uuid4().hex[:10]}"


def _excerpt(text: str, *, limit: int = 2400) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[:limit]}\n... [truncated]"


def _dedupe_str_list(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


class WorkflowEngine:
    """Composable two-stage orchestrator driving Specs through Dispatch and Converge."""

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
        self._lesson_provider: LessonProvider = lesson_provider or (lambda _spec: [])
        self._cli_flag = cli_project_flag
        self.handoff_channel = handoff_channel
        self.control_plane_syncer = control_plane_syncer
        self.project_id = project_id or config.project_name

    def sync_specs(self) -> list[SpecContract]:
        """Synchronize filesystem Spec contracts into SQLite `specs_index`."""
        specs = self.spec_store.list_specs(include_archived=True)
        self.store.sync_specs(specs)
        return specs

    # ------------------------------------------------------------------
    # Reusable Control-Plane Stage Primitives
    # ------------------------------------------------------------------

    def check_worktree_paths(
        self,
        spec: SpecContract,
        worktree_path: Path,
        *,
        base_sha: str | None = None,
    ) -> PathBoundaryCheck:
        """Deterministically verify worktree diff paths against allowed & protected rules."""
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
        """Execute deterministic stage-appropriate `verify_cmd` inside `worktree_path`."""
        if verify_cmd is not None and verify_cmd.strip():
            resolved_cmd = verify_cmd.strip()
        elif stage == "converge":
            resolved_cmd = self._converge_verify_profile(spec)
        else:
            resolved_cmd = self._dispatch_verify_profile(spec)
        return self.sandbox.run_verify(worktree_path, resolved_cmd)

    def review_worktree(
        self,
        spec: SpecContract,
        worktree_path: Path,
        *,
        base_sha: str | None = None,
        round_num: int = 0,
        run_id: str | None = None,
        runner: AgentRunner | None = None,
    ) -> ReviewResult:
        """Run strictly 0-Lessons Independent Review while asserting read-only worktree state."""
        resolved_base = base_sha or self.sandbox.resolve_base_sha(worktree_path, spec.target_branch)
        head_sha = self.sandbox.get_head_sha(worktree_path)
        diff_text = self.sandbox.get_diff(worktree_path, resolved_base)
        changed_files = self.sandbox.check_path_boundaries(
            worktree_path, resolved_base, spec
        ).changed_files

        before_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
        effective_runner = runner or self.review_runner
        review_res = effective_runner.run_review(
            ReviewRequest(
                run_id=run_id or f"review-{uuid4().hex[:8]}",
                spec=spec,
                worktree_path=worktree_path,
                base_sha=resolved_base,
                head_sha=head_sha,
                round_num=round_num,
                diff_text=diff_text,
                changed_files=changed_files,
            )
        )
        after_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
        if after_snapshot != before_snapshot:
            raise WorkspaceError(
                f"Independent reviewer mutated worktree state for {spec.id} "
                f"during read-only review (round {round_num})."
            )
        return review_res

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
    ) -> HandoffEnvelope:
        """Check paths, commit, push, open/update Bot PR per config, and publish `fc/state`."""
        resolved_base = base_sha or self.sandbox.resolve_base_sha(worktree_path, spec.target_branch)
        boundary = self.check_worktree_paths(spec, worktree_path, base_sha=resolved_base)
        if not boundary.passed:
            raise WorkspaceError(f"Path boundary violation before handoff: {boundary.reason}")

        resolved_branch = branch_name or f"fc/{spec.id}-{spec.slug}"
        commit_msg = commit_message or f"{spec.kind.value}: {spec.title} ({spec.id})"
        head_sha = self.sandbox.commit_all(worktree_path, commit_msg)

        wt_meta = self._safe_worktree_metadata(worktree_path)
        eff_ade_provider = ade_provider or wt_meta.get("ade_provider")
        eff_ade_workspace_ref = ade_workspace_ref or wt_meta.get("ade_workspace_ref")
        eff_review_profile = review_profile or self._dispatch_review_profile()
        eff_verify_profile = verify_profile or self._dispatch_verify_profile(spec)
        eff_lessons = _dedupe_str_list(list(lessons_used or []))
        executor_host = self.config.resolved_host_id()
        spec_sha = compute_spec_sha(spec)

        pr_body = self._render_spec_pr_body(
            spec=spec,
            spec_sha=spec_sha,
            dispatch_host=executor_host,
            dispatch_rounds=dispatch_rounds,
            coding_ms=coding_ms,
            lessons_used=eff_lessons,
            review_profile=eff_review_profile,
            verify_profile=eff_verify_profile,
        )

        pr_number: int | None = None
        pr_url: str | None = None
        if self.config.pr_creation_mode == PrCreationMode.LOCAL_BOT:
            pr = self.host.ensure_pull_request(
                spec=spec,
                branch_name=resolved_branch,
                target_branch=spec.target_branch,
                head_sha=head_sha,
                body=pr_body,
            )
            pr_number = pr.number
            pr_url = pr.url
            self._safe_attach_worktree_reference(worktree_path, url=pr.url, kind="pull_request")
        else:
            self._push_branch_only(
                branch_name=resolved_branch,
                head_sha=head_sha,
                force_push=True,
            )

        envelope = HandoffEnvelope(
            project_id=self.project_id,
            spec_id=spec.id,
            spec_sha=spec_sha,
            owner=spec.owner,
            executor_host=executor_host,
            stage=HandoffStage.HANDOFF,
            state=HandoffState.READY_FOR_CONVERGE,
            branch_name=resolved_branch,
            pr_number=pr_number,
            pr_url=pr_url,
            head_sha=head_sha,
            reviewed_head_sha=reviewed_head_sha or head_sha,
            review_profile=eff_review_profile,
            verify_profile=eff_verify_profile,
            dispatch_rounds=dispatch_rounds,
            coding_ms=coding_ms,
            local_review_ms=local_review_ms,
            lessons_used=eff_lessons,
            ade_provider=eff_ade_provider,
            ade_workspace_ref=eff_ade_workspace_ref,
            ade_session_ref=ade_session_ref,
        )

        channel = self._active_handoff_channel()
        if channel is not None:
            channel.publish_envelope(envelope)
        return envelope

    def inspect_pending_work(
        self,
        *,
        spec_id: str | None = None,
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
    ) -> list[dict[str, Any]]:
        """Side-effect-free eligibility check sharing `tick()`'s exact gating rules."""
        effective_role = self._resolve_worker_role(worker_role)
        effective_owner = self._resolve_owner_filter(owner_filter)
        target_spec_id = spec_id.strip().upper() if spec_id else None

        specs = self.spec_store.list_specs(include_archived=True)
        by_id = {spec.id: spec for spec in specs}
        envelopes = self._read_handoff_envelopes(pull_first=False)
        items: list[dict[str, Any]] = []
        seen_specs: set[str] = set()

        if effective_role in {WorkerRole.ALL, WorkerRole.CONVERGE}:
            # 1. Approval / CI check resumptions
            for spec in specs:
                if not self._matches_scope(spec, target_spec_id, effective_owner):
                    continue
                if spec.archived or spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED}:
                    continue
                latest = self.store.get_latest_run_for_spec(spec.id)
                if (
                    latest is None
                    or latest.phase != RunPhase.NEEDS_HUMAN
                    or latest.needs_human_gate != NeedsHumanGate.AWAITING_PR_APPROVAL
                ):
                    continue
                pr = self._safe_get_pr(latest.branch_name, latest.pr_number)
                if pr is None:
                    continue
                if (
                    pr.state == PullRequestState.MERGED
                    or (pr.head_sha and latest.head_sha and pr.head_sha != latest.head_sha)
                    or self._is_pr_ready_to_merge(spec.target_branch, pr)
                ):
                    seen_specs.add(spec.id)
                    items.append(
                        {
                            "spec_id": spec.id,
                            "action": "resume_approval",
                            "stage": "converge",
                            "owner": spec.owner,
                            "dispatch_mode": spec.dispatch_mode.value,
                            "target_branch": spec.target_branch,
                            "pr_number": pr.number,
                            "head_sha": pr.head_sha,
                            "reason": "PR ready for approval resumption or updated commit.",
                        }
                    )

            # 2. Handoff envelopes (`ready_for_converge`) & open PRs with updated `head_sha`
            for spec, env, pr, reason in self._find_converge_candidates(
                specs=specs,
                envelopes=envelopes,
                target_spec_id=target_spec_id,
                effective_owner=effective_owner,
                effective_role=effective_role,
                skip_ids=seen_specs,
            ):
                seen_specs.add(spec.id)
                items.append(
                    {
                        "spec_id": spec.id,
                        "action": "converge",
                        "stage": "converge",
                        "owner": spec.owner,
                        "dispatch_mode": spec.dispatch_mode.value,
                        "target_branch": spec.target_branch,
                        "pr_number": pr.number if pr else (env.pr_number if env else None),
                        "head_sha": pr.head_sha if pr else (env.head_sha if env else None),
                        "reason": reason,
                    }
                )

            # 3. Drained Promotion Specs
            for spec in specs:
                if spec.id in seen_specs or not spec.is_promotion:
                    continue
                if not self._matches_scope(spec, target_spec_id, effective_owner):
                    continue
                if not self._is_spec_dispatchable_base(spec, by_id, envelopes):
                    continue
                if not self._is_promotion_drained(spec, specs):
                    continue
                seen_specs.add(spec.id)
                items.append(
                    {
                        "spec_id": spec.id,
                        "action": "promote",
                        "stage": "converge",
                        "owner": spec.owner,
                        "dispatch_mode": spec.dispatch_mode.value,
                        "target_branch": spec.target_branch,
                        "pr_number": None,
                        "head_sha": None,
                        "reason": (
                            f"Promotion branch {spec.promote_from!r} drained and ready to promote."
                        ),
                    }
                )

        if effective_role in {WorkerRole.ALL, WorkerRole.DISPATCH}:
            for spec in specs:
                if spec.id in seen_specs or spec.is_promotion:
                    continue
                if not self._matches_scope(spec, target_spec_id, effective_owner):
                    continue
                if not self._matches_dispatch_mode(spec, effective_role):
                    continue
                if not self._is_spec_dispatchable_base(spec, by_id, envelopes):
                    continue
                seen_specs.add(spec.id)
                items.append(
                    {
                        "spec_id": spec.id,
                        "action": "dispatch",
                        "stage": "dispatch",
                        "owner": spec.owner,
                        "dispatch_mode": spec.dispatch_mode.value,
                        "target_branch": spec.target_branch,
                        "pr_number": None,
                        "head_sha": None,
                        "reason": "Ready Spec eligible for Dispatch.",
                    }
                )

        return items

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
            # Completed Stage 1 (`dispatch`) runs awaiting remote Converge are NOT interrupted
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
                    self.sandbox.cleanup_worktree(Path(run.worktree_path))
                self.spec_store.archive_spec(run.spec_id)
                self._finalize_control_plane_archive(run.spec_id)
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
                channel = self._active_handoff_channel()
                if channel is not None:
                    with contextlib.suppress(Exception):
                        channel.clear_envelope(self.project_id, run.spec_id)
                self.store.append_event(
                    "run.recovered",
                    f"Reset interrupted pre-PR run {run.id} ({run.spec_id}) to ready.",
                    spec_id=run.spec_id,
                    run_id=run.id,
                    payload={"outcome": "ready"},
                )
                recovered.append(updated)
            else:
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
                channel = self._active_handoff_channel()
                if channel is not None:
                    rec_stage = (
                        HandoffStage.DISPATCH
                        if run.stage == RunStage.DISPATCH
                        else HandoffStage.CONVERGE
                    )
                    spec_sha = compute_spec_sha(existing_spec) if existing_spec is not None else ""
                    with contextlib.suppress(Exception):
                        channel.publish_envelope(
                            HandoffEnvelope(
                                project_id=self.project_id,
                                spec_id=run.spec_id,
                                spec_sha=spec_sha,
                                owner=existing_spec.owner if existing_spec is not None else None,
                                executor_host=run.executor_host or self.config.resolved_host_id(),
                                stage=rec_stage,
                                state=HandoffState.NEEDS_HUMAN,
                                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                                reason=reason,
                                error_excerpt=_excerpt(reason, limit=1200),
                                branch_name=run.branch_name,
                                pr_number=run.pr_number,
                                pr_url=run.pr_url,
                                head_sha=run.head_sha,
                                dispatch_rounds=run.autofix_round,
                                coding_ms=run.coding_ms,
                                lessons_used=list(run.lessons_used),
                                ade_provider=run.ade_provider,
                                ade_workspace_ref=run.ade_workspace_ref,
                                ade_session_ref=run.coding_session_ref,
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
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
    ) -> list[RunRecord]:
        """Run one orchestration cycle honoring `worker_role`, `dispatch_mode`, and `owner`."""
        effective_role = self._resolve_worker_role(worker_role)
        effective_owner = self._resolve_owner_filter(owner_filter)
        target_spec_id = spec_id.strip().upper() if spec_id else None

        specs = self.sync_specs()
        by_id = {spec.id: spec for spec in specs}
        envelopes = self._read_handoff_envelopes(pull_first=True)
        processed: list[RunRecord] = []
        processed_spec_ids: set[str] = set()

        # --------------------------------------------------------------
        # Stage 2 (`Converge`): Approval resumption, Handoff pickup,
        # Manual-push recovery, and Promotion Specs
        # --------------------------------------------------------------
        if effective_role in {WorkerRole.ALL, WorkerRole.CONVERGE}:
            # 1. Check Specs waiting on protected-branch human PR approval or CI checks
            for spec in specs:
                if not self._matches_scope(spec, target_spec_id, effective_owner):
                    continue
                if spec.archived or spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED}:
                    continue
                latest = self.store.get_latest_run_for_spec(spec.id)
                if (
                    latest is None
                    or latest.phase != RunPhase.NEEDS_HUMAN
                    or latest.needs_human_gate != NeedsHumanGate.AWAITING_PR_APPROVAL
                ):
                    continue

                pr = self.host.get_pull_request(
                    branch_name=latest.branch_name,
                    pr_number=latest.pr_number,
                )
                if pr is None:
                    continue
                if pr.state == PullRequestState.MERGED:
                    merged_run = self._record_external_merge(spec, latest, pr)
                    processed.append(merged_run)
                    processed_spec_ids.add(spec.id)
                    specs = self.sync_specs()
                    by_id = {item.id: item for item in specs}
                    envelopes = self._read_handoff_envelopes(pull_first=False)
                elif pr.head_sha and latest.head_sha and pr.head_sha != latest.head_sha:
                    # Manual push advanced PR while awaiting approval -> re-run Converge
                    try:
                        converged = self.converge_spec(
                            spec,
                            handoff=envelopes.get(spec.id),
                            pr=pr,
                            worker_role=effective_role,
                        )
                    except ClaimConflictError as exc:
                        self.store.append_event(
                            "spec.claim_skipped",
                            f"Skipped Converge claim for {spec.id}: {exc}",
                            spec_id=spec.id,
                        )
                        continue
                    processed.append(converged)
                    processed_spec_ids.add(spec.id)
                    specs = self.sync_specs()
                    by_id = {item.id: item for item in specs}
                    envelopes = self._read_handoff_envelopes(pull_first=False)
                elif self._is_pr_ready_to_merge(spec.target_branch, pr):
                    merged_run = self._complete_merge(spec, latest, pr)
                    processed.append(merged_run)
                    processed_spec_ids.add(spec.id)
                    specs = self.sync_specs()
                    by_id = {item.id: item for item in specs}
                    envelopes = self._read_handoff_envelopes(pull_first=False)

            # 2. Pick up `ready_for_converge` handoffs & open PRs with advanced `head_sha`
            converge_candidates = self._find_converge_candidates(
                specs=specs,
                envelopes=envelopes,
                target_spec_id=target_spec_id,
                effective_owner=effective_owner,
                effective_role=effective_role,
                skip_ids=processed_spec_ids,
            )
            for spec, env, pr, _reason in converge_candidates:
                if self._available_slots() <= 0 and target_spec_id is None:
                    break
                try:
                    converged = self.converge_spec(
                        spec,
                        handoff=env,
                        pr=pr,
                        worker_role=effective_role,
                    )
                except ClaimConflictError as exc:
                    self.store.append_event(
                        "spec.claim_skipped",
                        f"Skipped Converge claim for {spec.id}: {exc}",
                        spec_id=spec.id,
                    )
                    continue
                processed.append(converged)
                processed_spec_ids.add(spec.id)
                specs = self.sync_specs()
                by_id = {item.id: item for item in specs}
                envelopes = self._read_handoff_envelopes(pull_first=False)

            # 3. Promotion Specs (`spec.is_promotion`) route strictly to Converge
            for spec in specs:
                if self._available_slots() <= 0 and target_spec_id is None:
                    break
                if spec.id in processed_spec_ids or not spec.is_promotion:
                    continue
                if not self._matches_scope(spec, target_spec_id, effective_owner):
                    continue
                if spec.archived or spec.status != SpecStatus.READY:
                    continue
                if not self._enforce_spec_review_gate(spec):
                    continue
                if not self._is_spec_dispatchable_base(spec, by_id, envelopes):
                    continue
                if not self._is_promotion_drained(spec, specs):
                    continue
                try:
                    finished_run = self.execute_promotion(spec)
                except ClaimConflictError as exc:
                    self.store.append_event(
                        "spec.claim_skipped",
                        f"Skipped Promotion claim for {spec.id}: {exc}",
                        spec_id=spec.id,
                    )
                    continue
                processed.append(finished_run)
                processed_spec_ids.add(spec.id)
                specs = self.sync_specs()
                by_id = {item.id: item for item in specs}
                envelopes = self._read_handoff_envelopes(pull_first=False)

        # --------------------------------------------------------------
        # Stage 1 (`Dispatch`): Ready non-promotion Specs
        # --------------------------------------------------------------
        if effective_role in {WorkerRole.ALL, WorkerRole.DISPATCH}:
            available_slots = self._available_slots()
            for spec in specs:
                if available_slots <= 0 and target_spec_id is None:
                    break
                if spec.id in processed_spec_ids or spec.is_promotion:
                    continue
                if not self._matches_scope(spec, target_spec_id, effective_owner):
                    continue
                if not self._matches_dispatch_mode(spec, effective_role):
                    continue
                if spec.archived or spec.status != SpecStatus.READY:
                    continue
                if not self._enforce_spec_review_gate(spec):
                    continue
                if not self._is_spec_dispatchable_base(spec, by_id, envelopes):
                    continue

                try:
                    if effective_role == WorkerRole.DISPATCH:
                        finished_run = self.dispatch_spec(spec)
                    else:
                        finished_run = self.execute_spec(spec)
                except ClaimConflictError as exc:
                    self.store.append_event(
                        "spec.claim_skipped",
                        f"Skipped Dispatch claim for {spec.id}: {exc}",
                        spec_id=spec.id,
                    )
                    continue

                processed.append(finished_run)
                processed_spec_ids.add(spec.id)
                available_slots = max(0, available_slots - 1)
                specs = self.sync_specs()
                by_id = {item.id: item for item in specs}
                envelopes = self._read_handoff_envelopes(pull_first=False)

        return processed

    # ------------------------------------------------------------------
    # Stage 1: Dispatch Inner Producer Loop
    # ------------------------------------------------------------------

    def dispatch_spec(self, spec: SpecContract) -> RunRecord:
        """Run Stage 1 (`Dispatch` inner quality loop) and hand off clean candidate."""
        if spec.is_promotion:
            raise ValueError(f"Promotion Spec {spec.id} must execute in Converge, not Dispatch.")
        run, _envelope = self._run_dispatch_stage(spec, stage=RunStage.DISPATCH)
        return run

    def execute_spec(self, spec: SpecContract) -> RunRecord:
        """Execute full Solo/Same-Host lifecycle: Stage 1 (`Dispatch`) -> Stage 2 (`Converge`)."""
        if spec.is_promotion:
            return self.execute_promotion(spec)
        run, envelope = self._run_dispatch_stage(spec, stage=RunStage.FULL)
        if envelope is None:
            return run
        return self.converge_spec(
            spec,
            handoff=envelope,
            existing_run=run,
            worker_role=WorkerRole.ALL,
        )

    def _run_dispatch_stage(
        self,
        spec: SpecContract,
        *,
        stage: RunStage,
    ) -> tuple[RunRecord, HandoffEnvelope | None]:
        original_spec_raw = self.spec_store.resolve_spec_path(spec).read_text(encoding="utf-8")
        branch_name = f"fc/{spec.id}-{spec.slug}"
        executor_host = self.config.resolved_host_id()
        spec_sha = compute_spec_sha(spec)
        channel = self._active_handoff_channel()

        # Atomically claim Spec on `fc/state` BEFORE creating local RunRecord
        if channel is not None:
            channel.claim_spec(
                HandoffEnvelope(
                    project_id=self.project_id,
                    spec_id=spec.id,
                    spec_sha=spec_sha,
                    owner=spec.owner,
                    executor_host=executor_host,
                    stage=HandoffStage.DISPATCH,
                    state=HandoffState.CLAIMING,
                    branch_name=branch_name,
                )
            )

        run_id = self.store.next_run_id()
        active_lessons = self._lesson_provider(spec)
        lesson_ids = [lesson.id for lesson in active_lessons]
        max_dispatch_rounds = self._resolve_dispatch_autofix_rounds(stage)

        self.sync_specs()

        run = RunRecord(
            id=run_id,
            spec_id=spec.id,
            phase=RunPhase.CODING,
            branch_name=branch_name,
            target_branch=spec.target_branch,
            max_autofix_rounds=max_dispatch_rounds,
            lessons_used=lesson_ids,
            stage=stage,
            executor_host=executor_host,
        )
        self.store.create_run(run)
        self.store.append_event(
            "run.started",
            f"Started {stage.value} run {run.id} for {spec.id}.",
            spec_id=spec.id,
            run_id=run.id,
            payload={"branch": branch_name, "lessons": lesson_ids, "stage": stage.value},
        )

        # Lazy integration branch provisioning & cross-branch dependency ancestor check
        provision_err = self._ensure_target_branch_ready(spec, run)
        if provision_err is not None:
            paused = self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=provision_err,
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                publish_handoff_stage=HandoffStage.DISPATCH,
                error_excerpt=provision_err,
            )
            return paused, None

        try:
            worktree_path, base_sha = self.sandbox.prepare_worktree(
                spec.id, branch_name, spec.target_branch
            )
        except WorkspaceError as exc:
            paused = self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=str(exc),
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                publish_handoff_stage=HandoffStage.DISPATCH,
                error_excerpt=str(exc),
            )
            return paused, None

        wt_meta = self._safe_worktree_metadata(worktree_path)
        run = self.store.update_run(
            run.model_copy(
                update={
                    "worktree_path": str(worktree_path),
                    "base_sha": base_sha,
                    "ade_provider": wt_meta.get("ade_provider"),
                    "ade_workspace_ref": wt_meta.get("ade_workspace_ref"),
                }
            )
        )
        self._safe_report_worktree_status(
            worktree_path,
            status="in_progress",
            comment=f"Dispatch coding started for {spec.id} ({run.id}).",
        )

        if channel is not None:
            channel.publish_envelope(
                HandoffEnvelope(
                    project_id=self.project_id,
                    spec_id=spec.id,
                    spec_sha=spec_sha,
                    owner=spec.owner,
                    executor_host=executor_host,
                    stage=HandoffStage.DISPATCH,
                    state=HandoffState.RUNNING,
                    branch_name=branch_name,
                    lessons_used=lesson_ids,
                    ade_provider=run.ade_provider,
                    ade_workspace_ref=run.ade_workspace_ref,
                )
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
            paused = self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=f"Coding runner failed: {exc}",
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                publish_handoff_stage=HandoffStage.DISPATCH,
                error_excerpt=str(exc),
            )
            return paused, None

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

        # Bounded inner quality loop BEFORE committing/pushing/opening PR
        round_num = 0
        local_review_ms = 0
        last_review_summary = ""
        while True:
            self._enforce_spec_immutability(spec, original_spec_raw)

            # 1. Deterministic Path Boundary Check BEFORE review/verify/commit
            boundary = self.check_worktree_paths(spec, worktree_path, base_sha=base_sha)
            self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=round_num,
                    kind=StepKind.PATH_CHECK,
                    status=StepStatus.PASSED if boundary.passed else StepStatus.FAILED,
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
                paused = self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                    reason=boundary.reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    publish_handoff_stage=HandoffStage.DISPATCH,
                    error_excerpt=boundary.reason,
                )
                return paused, None

            # 2. Epistemically Isolated Independent Code Review (ZERO lessons, read-only guard)
            run = self._set_run_phase(run, RunPhase.IN_REVIEW)
            self._safe_report_worktree_status(
                worktree_path,
                status="in_review",
                comment=f"Running Dispatch Independent Review (round {round_num}).",
            )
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
                review_res = self.review_worktree(
                    spec,
                    worktree_path,
                    base_sha=base_sha,
                    round_num=round_num,
                    run_id=run.id,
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
                paused = self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=f"Independent review failed: {exc}",
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    publish_handoff_stage=HandoffStage.DISPATCH,
                    error_excerpt=str(exc),
                )
                return paused, None

            self.store.add_findings(review_res.findings)
            last_review_summary = review_res.summary
            local_review_ms += review_res.duration_ms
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

            if not review_res.passed:
                blocking = [f for f in review_res.findings if f.severity.blocks_merge]
                if round_num >= max_dispatch_rounds:
                    titles = ", ".join(item.title for item in blocking[:3])
                    reason = (
                        f"Circuit breaker tripped after {round_num} autofix round(s); "
                        f"unresolved review findings: {titles}"
                    )
                    paused = self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=reason,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        publish_handoff_stage=HandoffStage.DISPATCH,
                        error_excerpt=titles,
                    )
                    return paused, None
                round_num += 1
                run, ok = self._execute_autofix_round(
                    spec=spec,
                    run=run,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    round_num=round_num,
                    active_lessons=active_lessons,
                    prior_findings=blocking,
                    verify_failure_output="",
                    runner=self.runner,
                    publish_handoff_stage=HandoffStage.DISPATCH,
                )
                if not ok:
                    return run, None
                continue

            # 3. Deterministic Local Control-Plane Verification
            run = self._set_run_phase(run, RunPhase.VERIFYING)
            recheck = self.check_worktree_paths(spec, worktree_path, base_sha=base_sha)
            if not recheck.passed:
                paused = self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                    reason=recheck.reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    publish_handoff_stage=HandoffStage.DISPATCH,
                    error_excerpt=recheck.reason,
                )
                return paused, None

            verify_cmd = self._dispatch_verify_profile(spec)
            verify_step = self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=round_num,
                    kind=StepKind.VERIFY,
                    status=StepStatus.RUNNING,
                    summary=f"Executing verify_cmd: {verify_cmd}",
                )
            )
            cmd_res = self.verify_worktree(
                spec, worktree_path, stage="dispatch", verify_cmd=verify_cmd
            )
            verify_summary = (
                f"Verification passed ({verify_cmd})"
                if cmd_res.succeeded
                else f"Verification failed (exit={cmd_res.exit_code})"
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
                failure_log = cmd_res.combined_output
                if round_num >= max_dispatch_rounds:
                    reason = (
                        f"Circuit breaker tripped: verification failed after "
                        f"{round_num} autofix round(s) ({verify_cmd})."
                    )
                    paused = self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=reason,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        publish_handoff_stage=HandoffStage.DISPATCH,
                        error_excerpt=failure_log,
                    )
                    return paused, None
                round_num += 1
                run, ok = self._execute_autofix_round(
                    spec=spec,
                    run=run,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    round_num=round_num,
                    active_lessons=active_lessons,
                    prior_findings=[],
                    verify_failure_output=failure_log,
                    runner=self.runner,
                    publish_handoff_stage=HandoffStage.DISPATCH,
                )
                if not ok:
                    return run, None
                continue

            # 4. Inner quality loop green -> commit, push, open Bot PR (if local_bot), hand off!
            diff_text = self.sandbox.get_diff(worktree_path, base_sha)
            try:
                envelope = self.handoff_worktree(
                    spec,
                    worktree_path,
                    base_sha=base_sha,
                    branch_name=branch_name,
                    commit_message=f"{spec.kind.value}: {spec.title} ({spec.id})",
                    coding_ms=run.coding_ms,
                    local_review_ms=local_review_ms,
                    dispatch_rounds=round_num,
                    lessons_used=run.lessons_used,
                    ade_provider=run.ade_provider,
                    ade_workspace_ref=run.ade_workspace_ref,
                    ade_session_ref=run.coding_session_ref,
                    review_profile=self._dispatch_review_profile(),
                    verify_profile=verify_cmd,
                )
            except Exception as exc:
                self.store.add_step(
                    TimelineStep(
                        id=_step_id(),
                        run_id=run.id,
                        round_num=round_num,
                        kind=StepKind.PR_SYNC,
                        status=StepStatus.FAILED,
                        summary=f"Handoff failed: {exc}",
                        finished_at=utc_now_iso(),
                    )
                )
                paused = self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=f"Dispatch handoff failed: {exc}",
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    publish_handoff_stage=HandoffStage.DISPATCH,
                    error_excerpt=str(exc),
                )
                return paused, None

            head_sha = envelope.head_sha or self.sandbox.get_head_sha(worktree_path)
            pr_info: PullRequestInfo | None = None
            if envelope.pr_number is not None:
                pr_info = self._safe_get_pr(branch_name, envelope.pr_number)
                if last_review_summary:
                    self.host.post_comment(
                        pr_number=envelope.pr_number,
                        body=(
                            f"[Dispatch Round {round_num} Independent Review] {last_review_summary}"
                        ),
                    )

            pr_mergeable = pr_info.mergeable if pr_info is not None else True
            sync_summary = (
                f"Synchronized PR #{envelope.pr_number} at {head_sha[:8]}"
                if envelope.pr_number is not None
                else f"Pushed branch {branch_name} at {head_sha[:8]} (shared_bot PR pending)"
            )
            self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=round_num,
                    kind=StepKind.PR_SYNC,
                    status=StepStatus.PASSED if pr_mergeable else StepStatus.FAILED,
                    summary=sync_summary,
                    diff_excerpt=_excerpt(diff_text),
                    finished_at=utc_now_iso(),
                )
            )
            run = self.store.update_run(
                run.model_copy(
                    update={
                        "head_sha": head_sha,
                        "pr_number": envelope.pr_number,
                        "pr_url": envelope.pr_url,
                        "pr_approved": pr_info.approved if pr_info is not None else False,
                    }
                )
            )
            if not pr_mergeable:
                conflict_msg = (
                    f"PR #{envelope.pr_number} has a Git merge conflict with {spec.target_branch}."
                )
                paused = self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=conflict_msg,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    publish_handoff_stage=HandoffStage.DISPATCH,
                    error_excerpt=conflict_msg,
                )
                return paused, None

            self._safe_report_worktree_status(
                worktree_path,
                status="in_review",
                comment=sync_summary,
            )

            if stage == RunStage.DISPATCH:
                run = self.store.update_run(
                    run.model_copy(
                        update={
                            "phase": RunPhase.IN_REVIEW,
                            "needs_human_gate": None,
                            "status_reason": f"Handed off to Converge ({head_sha[:8]}).",
                            "finished_at": utc_now_iso(),
                        }
                    )
                )
                self.store.append_event(
                    "run.handed_off",
                    f"Dispatched {spec.id} ({head_sha[:8]}) and handed off to Converge.",
                    spec_id=spec.id,
                    run_id=run.id,
                    payload={
                        "head_sha": head_sha,
                        "pr_number": envelope.pr_number,
                        "pr_url": envelope.pr_url,
                    },
                )

            return run, envelope

    # ------------------------------------------------------------------
    # Stage 2: Converge Outer Integration & Governance Loop
    # ------------------------------------------------------------------

    def converge_spec(
        self,
        spec: SpecContract,
        *,
        handoff: HandoffEnvelope | None = None,
        pr: PullRequestInfo | None = None,
        existing_run: RunRecord | None = None,
        worker_role: WorkerRole | str | None = None,
    ) -> RunRecord:
        """Run Stage 2 (`Converge`): authoritative review/verify/autofix, gating, merge, archive."""
        if spec.is_promotion:
            return self.execute_promotion(spec)

        effective_role = self._resolve_worker_role(worker_role)
        original_spec_raw = self.spec_store.resolve_spec_path(spec).read_text(encoding="utf-8")
        executor_host = self.config.resolved_host_id()
        current_spec_sha = compute_spec_sha(spec)
        branch_name = (
            (handoff.branch_name if handoff and handoff.branch_name else None)
            or (pr.branch_name if pr and pr.branch_name else None)
            or (existing_run.branch_name if existing_run else None)
            or f"fc/{spec.id}-{spec.slug}"
        )

        if pr is None:
            pr = self._safe_get_pr(
                branch_name,
                handoff.pr_number
                if handoff
                else (existing_run.pr_number if existing_run else None),
            )
        pr_meta = parse_pr_metadata(pr.body) if pr is not None else None
        expected_spec_sha = (handoff.spec_sha if handoff and handoff.spec_sha else None) or (
            pr_meta.spec_sha if pr_meta and pr_meta.spec_sha else None
        )

        # Ignore externally closed PRs so Converge opens a clean replacement Bot PR
        if pr is not None and pr.state == PullRequestState.CLOSED:
            pr = None

        # Claim `converging` state in `fc/state` so sibling workers cannot race on active Converge
        channel = self._active_handoff_channel()
        if channel is not None:
            claim_lessons = (
                list(handoff.lessons_used)
                if handoff and handoff.lessons_used
                else (list(pr_meta.lessons_used) if pr_meta else [])
            )
            claim_coding_ms = (
                handoff.coding_ms if handoff else (pr_meta.coding_ms if pr_meta else 0)
            )
            channel.claim_spec(
                HandoffEnvelope(
                    project_id=self.project_id,
                    spec_id=spec.id,
                    spec_sha=expected_spec_sha or current_spec_sha,
                    owner=spec.owner,
                    executor_host=executor_host,
                    stage=HandoffStage.CONVERGE,
                    state=HandoffState.CONVERGING,
                    branch_name=branch_name,
                    pr_number=pr.number if pr else (handoff.pr_number if handoff else None),
                    pr_url=pr.url if pr else (handoff.pr_url if handoff else None),
                    head_sha=(pr.head_sha if pr and pr.head_sha else None)
                    or (handoff.head_sha if handoff else None),
                    reviewed_head_sha=handoff.reviewed_head_sha if handoff else None,
                    review_profile=handoff.review_profile if handoff else None,
                    verify_profile=handoff.verify_profile if handoff else None,
                    dispatch_rounds=handoff.dispatch_rounds
                    if handoff
                    else (pr_meta.dispatch_rounds if pr_meta else 0),
                    coding_ms=claim_coding_ms,
                    local_review_ms=handoff.local_review_ms if handoff else 0,
                    lessons_used=claim_lessons,
                    ade_provider=handoff.ade_provider if handoff else None,
                    ade_workspace_ref=handoff.ade_workspace_ref if handoff else None,
                    ade_session_ref=handoff.ade_session_ref if handoff else None,
                ),
                allow_same_host_reclaim=(existing_run is not None),
            )

        # Reuse RunRecord on same-host `worker_role=all`, or create new Converge RunRecord
        if existing_run is not None:
            run = existing_run
        else:
            imported_coding_ms = (
                handoff.coding_ms if handoff else (pr_meta.coding_ms if pr_meta else 0)
            )
            imported_lessons = _dedupe_str_list(
                list(handoff.lessons_used)
                if handoff and handoff.lessons_used
                else (list(pr_meta.lessons_used) if pr_meta else [])
            )
            run_id = self.store.next_run_id()
            run = RunRecord(
                id=run_id,
                spec_id=spec.id,
                phase=RunPhase.VERIFYING,
                branch_name=branch_name,
                target_branch=spec.target_branch,
                head_sha=(pr.head_sha if pr and pr.head_sha else None)
                or (handoff.head_sha if handoff else None),
                max_autofix_rounds=self.config.max_autofix_rounds,
                pr_number=pr.number if pr else (handoff.pr_number if handoff else None),
                pr_url=pr.url if pr else (handoff.pr_url if handoff else None),
                pr_approved=pr.approved if pr else False,
                lessons_used=imported_lessons,
                coding_ms=imported_coding_ms,
                stage=RunStage.CONVERGE,
                executor_host=executor_host,
                ade_provider=handoff.ade_provider if handoff else None,
                ade_workspace_ref=handoff.ade_workspace_ref if handoff else None,
                coding_session_ref=(
                    handoff.ade_session_ref
                    if (
                        handoff is not None
                        and handoff.executor_host == executor_host
                        and not self._has_distinct_converge_runner()
                    )
                    else None
                ),
            )
            self.store.create_run(run)
            self.store.append_event(
                "run.started",
                f"Started converge run {run.id} for {spec.id}.",
                spec_id=spec.id,
                run_id=run.id,
                payload={
                    "branch": branch_name,
                    "pr_number": run.pr_number,
                    "stage": RunStage.CONVERGE.value,
                },
            )

        # Already merged externally?
        if pr is not None and pr.state == PullRequestState.MERGED:
            return self._record_external_merge(spec, run, pr)

        # Verify Spec contract SHA has not drifted since Dispatch
        if expected_spec_sha and expected_spec_sha != current_spec_sha:
            drift_reason = (
                f"Spec contract drift detected for {spec.id}: handoff spec_sha "
                f"({expected_spec_sha[:12]}) does not match synced spec_sha "
                f"({current_spec_sha[:12]})."
            )
            return self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=drift_reason,
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                publish_handoff_stage=HandoffStage.CONVERGE,
                error_excerpt=drift_reason,
            )

        # Zero redundant work in single-host mode when already verified on identical head/profiles
        same_host_verified = (
            effective_role == WorkerRole.ALL
            and existing_run is not None
            and handoff is not None
            and handoff.executor_host == executor_host
            and handoff.head_sha is not None
            and handoff.reviewed_head_sha == handoff.head_sha
            and (pr is None or not pr.head_sha or pr.head_sha == handoff.head_sha)
            and handoff.review_profile == self._converge_review_profile()
            and handoff.verify_profile == self._converge_verify_profile(spec)
            and not self._has_distinct_converge_runner()
        )
        if same_host_verified:
            assert handoff is not None
            if pr is None:
                pr_body = self._render_spec_pr_body(
                    spec=spec,
                    spec_sha=current_spec_sha,
                    dispatch_host=handoff.executor_host,
                    dispatch_rounds=handoff.dispatch_rounds,
                    coding_ms=run.coding_ms,
                    lessons_used=run.lessons_used,
                    review_profile=handoff.review_profile,
                    verify_profile=handoff.verify_profile,
                )
                try:
                    pr = self.host.ensure_pull_request(
                        spec=spec,
                        branch_name=branch_name,
                        target_branch=spec.target_branch,
                        head_sha=handoff.head_sha or "",
                        body=pr_body,
                    )
                except Exception as exc:
                    self.store.add_step(
                        TimelineStep(
                            id=_step_id(),
                            run_id=run.id,
                            round_num=0,
                            kind=StepKind.PR_SYNC,
                            status=StepStatus.FAILED,
                            summary=f"Failed to synchronize PR: {exc}",
                            finished_at=utc_now_iso(),
                        )
                    )
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=f"Failed to synchronize PR during Converge: {exc}",
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        publish_handoff_stage=HandoffStage.CONVERGE,
                        error_excerpt=str(exc),
                    )
                run = self.store.update_run(
                    run.model_copy(
                        update={
                            "pr_number": pr.number,
                            "pr_url": pr.url,
                            "pr_approved": pr.approved,
                        }
                    )
                )
                if run.worktree_path:
                    self._safe_attach_worktree_reference(
                        Path(run.worktree_path), url=pr.url, kind="pull_request"
                    )

            refreshed_pr = self._safe_get_pr(branch_name, pr.number) or pr
            run = self.store.update_run(
                run.model_copy(update={"pr_approved": refreshed_pr.approved})
            )
            if not refreshed_pr.mergeable:
                conflict_msg = (
                    f"PR #{refreshed_pr.number} has merge conflicts with {spec.target_branch}."
                )
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=conflict_msg,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    publish_handoff_stage=HandoffStage.CONVERGE,
                    error_excerpt=conflict_msg,
                )

            if refreshed_pr.checks_status != CheckStatus.FAILED:
                self._safe_set_commit_status(
                    sha=run.head_sha or refreshed_pr.head_sha,
                    state="success",
                    context="forgecruise/converge",
                    description=f"Verified {spec.id} for {spec.target_branch}",
                )
                if not self._is_pr_ready_to_merge(spec.target_branch, refreshed_pr):
                    return self._pause_for_approval_or_checks(spec, run, refreshed_pr)
                return self._complete_merge(spec, run, refreshed_pr)
            # If host CI checks failed, fall through to authoritative Converge loop below!

        # --------------------------------------------------------------
        # Authoritative Converge Path (cross-host, updated head_sha,
        # distinct converge runner/verify_cmd, or failed host CI checks)
        # --------------------------------------------------------------
        try:
            worktree_path, base_sha = self._prepare_converge_worktree(
                spec=spec,
                branch_name=branch_name,
                existing_run=existing_run,
                pr=pr,
            )
        except WorkspaceError as exc:
            return self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=str(exc),
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                publish_handoff_stage=HandoffStage.CONVERGE,
                error_excerpt=str(exc),
            )

        head_sha = self.sandbox.get_head_sha(worktree_path)
        expected_head_sha = (pr.head_sha if pr is not None and pr.head_sha else None) or (
            handoff.head_sha if handoff is not None and handoff.head_sha else None
        )
        if expected_head_sha and head_sha != expected_head_sha:
            mismatch_reason = (
                f"Checked-out branch {branch_name!r} is at stale commit {head_sha[:8]}, "
                f"expected {expected_head_sha[:8]}; fetch latest remote branch before retrying."
            )
            return self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=mismatch_reason,
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                publish_handoff_stage=HandoffStage.CONVERGE,
                error_excerpt=mismatch_reason,
            )

        run = self.store.update_run(
            run.model_copy(
                update={
                    "worktree_path": str(worktree_path),
                    "base_sha": base_sha,
                    "head_sha": head_sha,
                }
            )
        )
        self._safe_report_worktree_status(
            worktree_path,
            status="in_review",
            comment=f"Converging {spec.id} at {head_sha[:8]}.",
        )

        active_lessons = self._lesson_provider(spec)

        dispatch_host = (
            (handoff.executor_host if handoff else None)
            or (pr_meta.dispatch_host if pr_meta else None)
            or executor_host
        )
        dispatch_rounds = (
            handoff.dispatch_rounds
            if handoff
            else (pr_meta.dispatch_rounds if pr_meta else run.autofix_round)
        )

        round_offset = existing_run.autofix_round + 1 if existing_run is not None else 0
        round_num = 0
        while True:
            step_round = round_offset + round_num
            self._enforce_spec_immutability(spec, original_spec_raw)

            # 1. Zero-trust Path Boundary Audit
            boundary = self.check_worktree_paths(spec, worktree_path, base_sha=base_sha)
            self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=step_round,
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
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                    reason=boundary.reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    publish_handoff_stage=HandoffStage.CONVERGE,
                    error_excerpt=boundary.reason,
                )

            # 2. Commit Converge autofix edits (round > 0) BEFORE checking mergeability & pushing
            if round_num > 0:
                commit_msg = f"fix: address converge review and verify feedback (round {round_num})"
                head_sha = self.sandbox.commit_all(worktree_path, commit_msg)
            else:
                head_sha = self.sandbox.get_head_sha(worktree_path)

            # 3. Check mergeability of the exact commit against latest target_branch
            try:
                mergeable, conflict_files, _commits_ahead = self.sandbox.check_branch_mergeability(
                    head_sha, spec.target_branch
                )
            except WorkspaceError as exc:
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=str(exc),
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    publish_handoff_stage=HandoffStage.CONVERGE,
                    error_excerpt=str(exc),
                )
            if not mergeable:
                files_text = ", ".join(conflict_files) if conflict_files else "(unresolved)"
                conflict_reason = (
                    f"Branch {branch_name!r} has merge conflicts with "
                    f"{spec.target_branch!r} in: {files_text}"
                )
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=conflict_reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    publish_handoff_stage=HandoffStage.CONVERGE,
                    error_excerpt=conflict_reason,
                )

            diff_text = self.sandbox.get_diff(worktree_path, base_sha)
            pr_body = self._render_spec_pr_body(
                spec=spec,
                spec_sha=current_spec_sha,
                dispatch_host=dispatch_host,
                dispatch_rounds=dispatch_rounds,
                coding_ms=run.coding_ms,
                lessons_used=run.lessons_used,
                review_profile=self._converge_review_profile(),
                verify_profile=self._converge_verify_profile(spec),
            )
            if pr is None or round_num > 0:
                try:
                    pr = self.host.ensure_pull_request(
                        spec=spec,
                        branch_name=branch_name,
                        target_branch=spec.target_branch,
                        head_sha=head_sha,
                        body=pr_body,
                    )
                except Exception as exc:
                    self.store.add_step(
                        TimelineStep(
                            id=_step_id(),
                            run_id=run.id,
                            round_num=step_round,
                            kind=StepKind.PR_SYNC,
                            status=StepStatus.FAILED,
                            summary=f"Failed to synchronize PR: {exc}",
                            finished_at=utc_now_iso(),
                        )
                    )
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=f"Failed to synchronize PR during Converge: {exc}",
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        publish_handoff_stage=HandoffStage.CONVERGE,
                        error_excerpt=str(exc),
                    )
                self._safe_attach_worktree_reference(worktree_path, url=pr.url, kind="pull_request")
                self.store.add_step(
                    TimelineStep(
                        id=_step_id(),
                        run_id=run.id,
                        round_num=step_round,
                        kind=StepKind.PR_SYNC,
                        status=StepStatus.PASSED if pr.mergeable else StepStatus.FAILED,
                        summary=f"Synchronized PR #{pr.number} at {head_sha[:8]}",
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
                conflict_msg = (
                    f"PR #{pr.number} has a Git merge conflict with {spec.target_branch}."
                )
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=conflict_msg,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    publish_handoff_stage=HandoffStage.CONVERGE,
                    error_excerpt=conflict_msg,
                )

            # 4. Authoritative Epistemically Isolated Independent Review (0 Lessons)
            run = self._set_run_phase(run, RunPhase.IN_REVIEW)
            review_step = self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=step_round,
                    kind=StepKind.REVIEW,
                    status=StepStatus.RUNNING,
                    summary=f"Dispatching Converge Independent Reviewer (round {round_num})",
                    lessons_injected=[],
                )
            )
            try:
                review_res = self.review_worktree(
                    spec,
                    worktree_path,
                    base_sha=base_sha,
                    round_num=step_round,
                    run_id=run.id,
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
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=f"Converge independent review failed: {exc}",
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    publish_handoff_stage=HandoffStage.CONVERGE,
                    error_excerpt=str(exc),
                )

            self.store.add_findings(review_res.findings)
            self.host.post_comment(
                pr_number=pr.number,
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

            if not review_res.passed:
                blocking = [f for f in review_res.findings if f.severity.blocks_merge]
                if round_num >= self.config.max_autofix_rounds:
                    titles = ", ".join(item.title for item in blocking[:3])
                    reason = (
                        f"Converge circuit breaker tripped after {round_num} autofix round(s); "
                        f"unresolved review findings: {titles}"
                    )
                    self._safe_set_commit_status(
                        sha=head_sha,
                        state="failure",
                        context="forgecruise/converge",
                        description=reason,
                    )
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=reason,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        publish_handoff_stage=HandoffStage.CONVERGE,
                        error_excerpt=titles,
                    )
                round_num += 1
                next_step_round = round_offset + round_num
                combined_lesson_ids = _dedupe_str_list(
                    [*run.lessons_used, *(lesson.id for lesson in active_lessons)]
                )
                if combined_lesson_ids != run.lessons_used:
                    run = self.store.update_run(
                        run.model_copy(update={"lessons_used": combined_lesson_ids})
                    )
                run, ok = self._execute_autofix_round(
                    spec=spec,
                    run=run,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    round_num=next_step_round,
                    active_lessons=active_lessons,
                    prior_findings=blocking,
                    verify_failure_output="",
                    runner=self.converge_runner,
                    publish_handoff_stage=HandoffStage.CONVERGE,
                )
                if not ok:
                    return run
                continue

            # 5. Authoritative Verification (`converge_verify_cmd`) + Host CI Checks
            run = self._set_run_phase(run, RunPhase.VERIFYING)
            recheck = self.check_worktree_paths(spec, worktree_path, base_sha=base_sha)
            if not recheck.passed:
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                    reason=recheck.reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    publish_handoff_stage=HandoffStage.CONVERGE,
                    error_excerpt=recheck.reason,
                )

            verify_cmd = self._converge_verify_profile(spec)
            verify_step = self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=step_round,
                    kind=StepKind.VERIFY,
                    status=StepStatus.RUNNING,
                    summary=f"Executing converge verify_cmd: {verify_cmd}",
                )
            )
            cmd_res = self.verify_worktree(
                spec, worktree_path, stage="converge", verify_cmd=verify_cmd
            )
            refreshed_pr = self._safe_get_pr(branch_name, pr.number) or pr
            verify_ok = (
                cmd_res.succeeded
                and refreshed_pr.checks_status != CheckStatus.FAILED
                and refreshed_pr.mergeable
            )
            checks_val = refreshed_pr.checks_status.value
            verify_summary = (
                f"Converge verification passed ({verify_cmd}) and host checks {checks_val}"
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
                conflict_msg = (
                    f"PR #{refreshed_pr.number} has merge conflicts with {spec.target_branch}."
                )
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=conflict_msg,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    publish_handoff_stage=HandoffStage.CONVERGE,
                    error_excerpt=conflict_msg,
                )

            if not verify_ok:
                failure_log = cmd_res.combined_output or refreshed_pr.checks_summary
                if round_num >= self.config.max_autofix_rounds:
                    reason = (
                        f"Converge circuit breaker tripped: verification failed after "
                        f"{round_num} autofix round(s) ({verify_cmd})."
                    )
                    self._safe_set_commit_status(
                        sha=head_sha,
                        state="failure",
                        context="forgecruise/converge",
                        description=reason,
                    )
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=reason,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        publish_handoff_stage=HandoffStage.CONVERGE,
                        error_excerpt=failure_log,
                    )
                round_num += 1
                next_step_round = round_offset + round_num
                combined_lesson_ids = _dedupe_str_list(
                    [*run.lessons_used, *(lesson.id for lesson in active_lessons)]
                )
                if combined_lesson_ids != run.lessons_used:
                    run = self.store.update_run(
                        run.model_copy(update={"lessons_used": combined_lesson_ids})
                    )
                run, ok = self._execute_autofix_round(
                    spec=spec,
                    run=run,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    round_num=next_step_round,
                    active_lessons=active_lessons,
                    prior_findings=[],
                    verify_failure_output=failure_log,
                    runner=self.converge_runner,
                    publish_handoff_stage=HandoffStage.CONVERGE,
                )
                if not ok:
                    return run
                continue

            # 6. Authoritative checks green -> Gate #4 or Merge!
            self._safe_set_commit_status(
                sha=head_sha,
                state="success",
                context="forgecruise/converge",
                description=f"Authoritative review and verify passed for {spec.id}",
            )
            if not self._is_pr_ready_to_merge(spec.target_branch, refreshed_pr):
                return self._pause_for_approval_or_checks(spec, run, refreshed_pr)

            return self._complete_merge(spec, run, refreshed_pr)

    # ------------------------------------------------------------------
    # Promotion Spec Execution State Machine (Converge-Only)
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

        executor_host = self.config.resolved_host_id()
        channel = self._active_handoff_channel()
        if channel is not None:
            channel.claim_spec(
                HandoffEnvelope(
                    project_id=self.project_id,
                    spec_id=spec.id,
                    spec_sha=compute_spec_sha(spec),
                    owner=spec.owner,
                    executor_host=executor_host,
                    stage=HandoffStage.CONVERGE,
                    state=HandoffState.CONVERGING,
                    branch_name=source_branch,
                )
            )

        run = RunRecord(
            id=run_id,
            spec_id=spec.id,
            phase=RunPhase.VERIFYING,
            branch_name=source_branch,
            target_branch=target_branch,
            max_autofix_rounds=max_rounds,
            lessons_used=[],
            stage=RunStage.CONVERGE,
            executor_host=executor_host,
        )
        self.store.create_run(run)
        self.store.append_event(
            "run.started",
            f"Started promotion run {run.id} for {spec.id} ({source_branch} -> {target_branch}).",
            spec_id=spec.id,
            run_id=run.id,
            payload={"branch": source_branch, "target_branch": target_branch, "promotion": True},
        )

        # 1. Check branch mergeability & commits ahead before opening PR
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
                publish_handoff_stage=HandoffStage.CONVERGE,
                error_excerpt=str(exc),
            )

        if commits_ahead == 0:
            reason = (
                f"Promotion branch {source_branch!r} has 0 commits ahead of "
                f"{target_branch!r}; nothing to promote."
            )
            return self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=reason,
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                publish_handoff_stage=HandoffStage.CONVERGE,
                error_excerpt=reason,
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
                publish_handoff_stage=HandoffStage.CONVERGE,
                error_excerpt=conflict_reason,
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
                publish_handoff_stage=HandoffStage.CONVERGE,
                error_excerpt=str(exc),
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
        while True:
            self._enforce_spec_immutability(spec, original_spec_raw)

            boundary = self.sandbox.check_path_boundaries(
                worktree_path, merge_base_sha, envelope_spec
            )
            self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=round_num,
                    kind=StepKind.PATH_CHECK,
                    status=StepStatus.PASSED if boundary.passed else StepStatus.FAILED,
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
                    publish_handoff_stage=HandoffStage.CONVERGE,
                    error_excerpt=boundary.reason,
                )

            if round_num == 0 and spec.base_sync_strategy == BaseSyncStrategy.MERGE_BASE:
                sync_ok, new_base_sha, new_head_sha = self.sandbox.merge_target_into_worktree(
                    worktree_path, target_branch
                )
                if not sync_ok:
                    reason = (
                        f"Failed to merge {target_branch!r} into {source_branch!r} "
                        "during base_sync_strategy=merge_base."
                    )
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=reason,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        publish_handoff_stage=HandoffStage.CONVERGE,
                        error_excerpt=reason,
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
                            publish_handoff_stage=HandoffStage.CONVERGE,
                            error_excerpt=boundary.reason,
                        )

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
                    publish_handoff_stage=HandoffStage.CONVERGE,
                    error_excerpt=str(exc),
                )
            self._safe_attach_worktree_reference(worktree_path, url=pr.url, kind="pull_request")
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
                conflict_msg = (
                    f"Promotion PR #{pr.number} has a Git merge conflict with {target_branch}."
                )
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=conflict_msg,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    publish_handoff_stage=HandoffStage.CONVERGE,
                    error_excerpt=conflict_msg,
                )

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
                    review_res = self.review_worktree(
                        spec,
                        worktree_path,
                        base_sha=merge_base_sha,
                        round_num=round_num,
                        run_id=run.id,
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
                        publish_handoff_stage=HandoffStage.CONVERGE,
                        error_excerpt=str(exc),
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

                if not review_res.passed:
                    blocking = [f for f in review_res.findings if f.severity.blocks_merge]
                    if not self.config.promotion_autofix or round_num >= max_rounds:
                        titles = ", ".join(item.title for item in blocking[:3])
                        reason = (
                            f"Promotion circuit breaker tripped after {round_num} autofix "
                            f"round(s); unresolved review findings: {titles}"
                        )
                        return self._pause_needs_human(
                            spec=spec,
                            run=run,
                            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                            reason=reason,
                            suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                            publish_handoff_stage=HandoffStage.CONVERGE,
                            error_excerpt=titles,
                        )
                    round_num += 1
                    run = self.store.update_run(run.model_copy(update={"lessons_used": lesson_ids}))
                    run, ok = self._execute_autofix_round(
                        spec=envelope_spec,
                        run=run,
                        worktree_path=worktree_path,
                        base_sha=merge_base_sha,
                        round_num=round_num,
                        active_lessons=active_lessons,
                        prior_findings=blocking,
                        verify_failure_output="",
                        runner=self.converge_runner,
                        publish_handoff_stage=HandoffStage.CONVERGE,
                    )
                    if not ok:
                        return run
                    continue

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
                    publish_handoff_stage=HandoffStage.CONVERGE,
                    error_excerpt=recheck.reason,
                )

            verify_cmd = self._converge_verify_profile(spec)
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

            refreshed_pr = self._safe_get_pr(source_branch, pr.number) or pr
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
                conflict_msg = (
                    f"Promotion PR #{refreshed_pr.number} has merge conflicts with {target_branch}."
                )
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=conflict_msg,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    publish_handoff_stage=HandoffStage.CONVERGE,
                    error_excerpt=conflict_msg,
                )

            if not verify_ok:
                failure_log = cmd_res.combined_output or refreshed_pr.checks_summary
                if not self.config.promotion_autofix or round_num >= max_rounds:
                    reason = (
                        f"Promotion circuit breaker tripped: verification failed after "
                        f"{round_num} autofix round(s) ({verify_cmd})."
                    )
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=reason,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        publish_handoff_stage=HandoffStage.CONVERGE,
                        error_excerpt=failure_log,
                    )
                round_num += 1
                run = self.store.update_run(run.model_copy(update={"lessons_used": lesson_ids}))
                run, ok = self._execute_autofix_round(
                    spec=envelope_spec,
                    run=run,
                    worktree_path=worktree_path,
                    base_sha=merge_base_sha,
                    round_num=round_num,
                    active_lessons=active_lessons,
                    prior_findings=[],
                    verify_failure_output=failure_log,
                    runner=self.converge_runner,
                    publish_handoff_stage=HandoffStage.CONVERGE,
                )
                if not ok:
                    return run
                continue

            if not self._is_pr_ready_to_merge(target_branch, refreshed_pr):
                return self._pause_for_approval_or_checks(
                    spec, run, refreshed_pr, is_promotion=True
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

        live_pr = self.host.get_pull_request(
            branch_name=run.branch_name,
            pr_number=run.pr_number,
        )
        if live_pr is not None:
            if live_pr.state != PullRequestState.OPEN:
                raise ValueError(
                    f"PR #{live_pr.number} for {spec.id} is {live_pr.state.value}, not open"
                )
            if run.head_sha and live_pr.head_sha and live_pr.head_sha != run.head_sha:
                self.store.append_event(
                    "pr.head_advanced",
                    (
                        f"PR #{live_pr.number} for {spec.id} advanced to {live_pr.head_sha[:8]} "
                        f"(verified {run.head_sha[:8]}); re-verification required before approval."
                    ),
                    spec_id=spec.id,
                    run_id=run.id,
                    payload={
                        "pr_head_sha": live_pr.head_sha,
                        "verified_head_sha": run.head_sha,
                    },
                )
                return run

        pr = self.host.approve_pull_request(pr_number=run.pr_number, approver=approver)
        head_matches = not run.head_sha or not pr.head_sha or pr.head_sha == run.head_sha
        if not head_matches:
            self.store.append_event(
                "pr.head_advanced",
                (
                    f"PR #{pr.number} for {spec.id} advanced to {pr.head_sha[:8]} "
                    f"(verified {run.head_sha[:8] if run.head_sha else 'unknown'}); "
                    "re-verification required before merge."
                ),
                spec_id=spec.id,
                run_id=run.id,
                payload={"pr_head_sha": pr.head_sha, "verified_head_sha": run.head_sha},
            )
            return run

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
        ):
            return self._complete_merge(spec, run, pr)
        return run

    def retry_spec(self, spec_id: str) -> SpecContract:
        """Reset a `needs_human` Spec back to `ready`, abort paused run, and clear `fc/state`."""
        spec = self.spec_store.get_spec(spec_id)
        latest = self.store.get_latest_run_for_spec(spec.id)
        is_finished_dispatch = (
            latest is not None
            and latest.stage == RunStage.DISPATCH
            and latest.finished_at is not None
            and latest.phase.is_transient
        )
        if latest is not None and (latest.phase == RunPhase.NEEDS_HUMAN or is_finished_dispatch):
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
        channel = self._active_handoff_channel()
        if channel is not None:
            channel.clear_envelope(self.project_id, spec.id)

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
        """Abort any in-flight or paused run for `spec_id`, close Spec, and clear `fc/state`."""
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
        channel = self._active_handoff_channel()
        if channel is not None:
            channel.clear_envelope(self.project_id, spec.id)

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
    # Internal Routing, Profile & Handoff Helpers
    # ------------------------------------------------------------------

    def _resolve_worker_role(self, worker_role: WorkerRole | str | None) -> WorkerRole:
        if worker_role is None:
            return self.config.worker_role
        if isinstance(worker_role, WorkerRole):
            return worker_role
        return WorkerRole(worker_role.strip().lower())

    def _resolve_owner_filter(self, owner_filter: str | None) -> str | None:
        raw = owner_filter if owner_filter is not None else self.config.owner_filter
        if raw is None:
            return None
        cleaned = raw.strip()
        return cleaned.lower() if cleaned else None

    @staticmethod
    def _matches_scope(
        spec: SpecContract,
        target_spec_id: str | None,
        effective_owner: str | None,
    ) -> bool:
        if target_spec_id is not None and spec.id != target_spec_id:
            return False
        if effective_owner is None:
            return True
        return spec.owner is not None and spec.owner.strip().lower() == effective_owner

    def _matches_dispatch_mode(self, spec: SpecContract, effective_role: WorkerRole) -> bool:
        if effective_role == WorkerRole.CONVERGE:
            return False
        if effective_role == WorkerRole.DISPATCH:
            return spec.dispatch_mode in {DispatchMode.LOCAL, DispatchMode.ANY}
        # WorkerRole.ALL
        if self.config.handoff_mode == HandoffMode.GIT_STATE:
            return spec.dispatch_mode in {DispatchMode.SHARED, DispatchMode.ANY}
        return True

    def _available_slots(self) -> int:
        active_runs = [
            run
            for run in self.store.list_runs(phases=[p for p in RunPhase if p.is_transient])
            if not (run.stage == RunStage.DISPATCH and run.finished_at is not None)
        ]
        return max(0, self.config.max_concurrent_runs - len(active_runs))

    def _enforce_spec_review_gate(self, spec: SpecContract) -> bool:
        if spec.spec_review and not spec.spec_approved:
            self.spec_store.set_status(spec.id, SpecStatus.REVIEW_REQUIRED)
            self.sync_specs()
            self.store.append_event(
                "spec.review_required",
                f"Spec {spec.id} requires human spec approval before execution.",
                spec_id=spec.id,
            )
            return False
        return True

    def _resolve_dispatch_autofix_rounds(self, stage: RunStage) -> int:
        if stage == RunStage.FULL:
            default_dispatch = ProjectConfig.model_fields["max_dispatch_autofix_rounds"].default
            if (
                "max_dispatch_autofix_rounds" in self.config.model_fields_set
                and self.config.max_dispatch_autofix_rounds != default_dispatch
            ):
                return self.config.max_dispatch_autofix_rounds
            if self.config.handoff_mode == HandoffMode.NONE:
                return self.config.max_autofix_rounds
            if "max_dispatch_autofix_rounds" not in self.config.model_fields_set:
                return self.config.max_autofix_rounds
        return self.config.max_dispatch_autofix_rounds

    def _is_spec_dispatchable_base(
        self,
        spec: SpecContract,
        by_id: dict[str, SpecContract],
        envelopes: dict[str, HandoffEnvelope],
    ) -> bool:
        if spec.archived or spec.status != SpecStatus.READY:
            return False
        if spec.spec_review and not spec.spec_approved:
            return False
        latest = self.store.get_latest_run_for_spec(spec.id)
        bypassed_finished_dispatch = False
        if latest is not None and (
            latest.phase.is_transient or latest.phase == RunPhase.NEEDS_HUMAN
        ):
            is_finished_dispatch = (
                latest.stage == RunStage.DISPATCH and latest.finished_at is not None
            )
            if not (is_finished_dispatch and self.config.handoff_mode == HandoffMode.GIT_STATE):
                return False
            bypassed_finished_dispatch = True
        if self.config.handoff_mode == HandoffMode.GIT_STATE:
            env = envelopes.get(spec.id)
            if env is not None and env.state in _BLOCKING_HANDOFF_STATES:
                return False
            if env is None and bypassed_finished_dispatch and latest is not None:
                existing_pr = self._safe_get_pr(latest.branch_name, latest.pr_number)
                if existing_pr is not None and existing_pr.state == PullRequestState.MERGED:
                    return False
        return all(
            dep_id in by_id and by_id[dep_id].status == SpecStatus.MERGED
            for dep_id in spec.depends_on
        )

    def _find_converge_candidates(
        self,
        *,
        specs: list[SpecContract],
        envelopes: dict[str, HandoffEnvelope],
        target_spec_id: str | None,
        effective_owner: str | None,
        effective_role: WorkerRole,
        skip_ids: set[str],
    ) -> list[tuple[SpecContract, HandoffEnvelope | None, PullRequestInfo | None, str]]:
        candidates: list[
            tuple[SpecContract, HandoffEnvelope | None, PullRequestInfo | None, str]
        ] = []
        chosen: set[str] = set(skip_ids)
        by_id = {spec.id: spec for spec in specs}

        # 1. `ready_for_converge` envelopes from `fc/state`
        for spec in specs:
            if spec.id in chosen or spec.is_promotion:
                continue
            if not self._matches_scope(spec, target_spec_id, effective_owner):
                continue
            if spec.archived or spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED}:
                continue
            env = envelopes.get(spec.id)
            if env is None or env.state != HandoffState.READY_FOR_CONVERGE:
                continue
            latest = self.store.get_latest_run_for_spec(spec.id)
            if (
                latest is not None
                and latest.stage == RunStage.CONVERGE
                and latest.phase == RunPhase.NEEDS_HUMAN
                and env.head_sha is not None
                and latest.head_sha == env.head_sha
            ):
                continue
            chosen.add(spec.id)
            candidates.append(
                (spec, env, None, f"Handoff ready_for_converge from {env.executor_host}.")
            )

        # 2. Same-host completed `RunStage.DISPATCH` runs when `handoff_mode != git_state`
        if self.config.handoff_mode != HandoffMode.GIT_STATE:
            for spec in specs:
                if spec.id in chosen or spec.is_promotion:
                    continue
                if not self._matches_scope(spec, target_spec_id, effective_owner):
                    continue
                if spec.archived or spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED}:
                    continue
                latest = self.store.get_latest_run_for_spec(spec.id)
                if (
                    latest is None
                    or latest.stage != RunStage.DISPATCH
                    or latest.phase != RunPhase.IN_REVIEW
                    or latest.finished_at is None
                ):
                    continue
                pr = self._safe_get_pr(latest.branch_name, latest.pr_number)
                pr_meta = parse_pr_metadata(pr.body) if pr is not None else None
                local_env = HandoffEnvelope(
                    project_id=self.project_id,
                    spec_id=spec.id,
                    spec_sha=pr_meta.spec_sha if pr_meta else "",
                    owner=spec.owner,
                    executor_host=latest.executor_host or self.config.resolved_host_id(),
                    stage=HandoffStage.HANDOFF,
                    state=HandoffState.READY_FOR_CONVERGE,
                    branch_name=latest.branch_name,
                    pr_number=pr.number if pr is not None else latest.pr_number,
                    pr_url=pr.url if pr is not None else latest.pr_url,
                    head_sha=(pr.head_sha if pr and pr.head_sha else None) or latest.head_sha,
                    reviewed_head_sha=latest.head_sha,
                    review_profile=pr_meta.review_profile if pr_meta else None,
                    verify_profile=pr_meta.verify_profile if pr_meta else None,
                    dispatch_rounds=latest.autofix_round,
                    coding_ms=latest.coding_ms,
                    local_review_ms=latest.review_ms,
                    lessons_used=list(latest.lessons_used),
                    ade_provider=latest.ade_provider,
                    ade_workspace_ref=latest.ade_workspace_ref,
                    ade_session_ref=latest.coding_session_ref,
                )
                chosen.add(spec.id)
                candidates.append(
                    (
                        spec,
                        local_env,
                        pr,
                        (
                            f"Same-host Dispatch run {latest.id} ready for Converge "
                            f"at {(local_env.head_sha or '')[:8]}."
                        ),
                    )
                )

        # 3. Open PRs whose `head_sha` advanced after a circuit breaker / `needs_human`
        try:
            open_prs = self.host.list_open_pull_requests(branch_prefix="fc/")
        except Exception:
            open_prs = []

        known_ids = set(by_id.keys())
        for pr in open_prs:
            matched_id = self._spec_id_from_pr(pr, known_ids)
            if matched_id is None or matched_id in chosen:
                continue
            spec = by_id[matched_id]
            if (
                spec.is_promotion
                or spec.archived
                or spec.status
                in {
                    SpecStatus.MERGED,
                    SpecStatus.CLOSED,
                }
            ):
                continue
            if not self._matches_scope(spec, target_spec_id, effective_owner):
                continue

            latest = self.store.get_latest_run_for_spec(spec.id)
            env = envelopes.get(spec.id)
            if (
                latest is not None
                and latest.phase == RunPhase.NEEDS_HUMAN
                and latest.head_sha
                and (latest.stage != RunStage.DISPATCH or latest.pr_number is not None)
                and pr.head_sha
                and pr.head_sha != latest.head_sha
            ):
                chosen.add(spec.id)
                candidates.append(
                    (
                        spec,
                        env,
                        pr,
                        (
                            f"Open PR #{pr.number} advanced to {pr.head_sha[:8]} "
                            f"(previously {(latest.head_sha or '')[:8]})."
                        ),
                    )
                )
            elif (
                latest is None
                and env is not None
                and env.stage == HandoffStage.CONVERGE
                and env.state == HandoffState.NEEDS_HUMAN
                and env.head_sha
                and pr.head_sha
                and pr.head_sha != env.head_sha
            ):
                chosen.add(spec.id)
                candidates.append(
                    (
                        spec,
                        env,
                        pr,
                        (
                            f"Open PR #{pr.number} advanced to {pr.head_sha[:8]} "
                            f"(fc/state recorded {env.head_sha[:8]})."
                        ),
                    )
                )
            elif (
                latest is None
                and effective_role == WorkerRole.CONVERGE
                and self.config.handoff_mode != HandoffMode.GIT_STATE
            ):
                chosen.add(spec.id)
                candidates.append(
                    (
                        spec,
                        env,
                        pr,
                        f"Open PR #{pr.number} ready for Converge at {pr.head_sha[:8]}.",
                    )
                )

        return candidates

    @staticmethod
    def _spec_id_from_pr(pr: PullRequestInfo, known_ids: set[str]) -> str | None:
        meta = parse_pr_metadata(pr.body)
        if meta is not None and meta.spec_id in known_ids:
            return meta.spec_id
        branch = pr.branch_name.strip()
        if branch.startswith("fc/"):
            rest = branch[3:].upper()
            # Prefer longest matching Spec ID prefix to handle scoped IDs cleanly
            for sid in sorted(known_ids, key=len, reverse=True):
                if rest == sid or rest.startswith(f"{sid}-"):
                    return sid
        return None

    def _active_handoff_channel(self) -> GitStateChannel | None:
        if self.config.handoff_mode != HandoffMode.GIT_STATE:
            return None
        return self.handoff_channel

    def _read_handoff_envelopes(self, *, pull_first: bool) -> dict[str, HandoffEnvelope]:
        channel = self._active_handoff_channel()
        if channel is None:
            return {}
        try:
            envelopes = channel.list_envelopes(
                project_id=None if channel.single_repo else self.project_id,
                pull_first=pull_first,
            )
        except HandoffError:
            return {}
        return {item.spec_id.upper(): item for item in envelopes}

    def _has_distinct_converge_runner(self) -> bool:
        if self.converge_runner is not self.runner:
            return True
        if self.converge_review_runner is not self.review_runner:
            return True
        if (
            self.config.converge_runner is not None
            and self.config.converge_runner != self.config.runner
        ):
            return True
        return (
            self.config.converge_antigravity_model is not None
            and self.config.converge_antigravity_model != self.config.antigravity_model
        )

    def _dispatch_review_profile(self) -> str:
        return f"{self.config.runner.value}:{self.config.antigravity_model or 'default'}"

    def _converge_review_profile(self) -> str:
        if (
            self.config.converge_runner is not None
            or self.config.converge_antigravity_model is not None
        ):
            runner_kind = self.config.converge_runner or self.config.runner
            model = self.config.converge_antigravity_model or self.config.antigravity_model
            return f"{runner_kind.value}:{model or 'default'}"
        if self.converge_review_runner is not self.review_runner:
            return f"{self._dispatch_review_profile()}:converge"
        return self._dispatch_review_profile()

    def _dispatch_verify_profile(self, spec: SpecContract) -> str:
        return spec.verify_cmd or self.config.dispatch_verify_cmd or self.config.default_verify_cmd

    def _converge_verify_profile(self, spec: SpecContract) -> str:
        return spec.verify_cmd or self.config.converge_verify_cmd or self.config.default_verify_cmd

    def _push_branch_only(
        self,
        *,
        branch_name: str,
        head_sha: str,
        force_push: bool = True,
    ) -> None:
        push_fn = getattr(self.host, "push_branch_ref", None)
        if not callable(push_fn):
            raise WorkspaceError(
                f"Host adapter {type(self.host).__name__} does not implement "
                "push_branch_ref required for pr_creation_mode='shared_bot'."
            )
        push_fn(branch_name=branch_name, head_sha=head_sha, force_push=force_push)

    def _prepare_converge_worktree(
        self,
        *,
        spec: SpecContract,
        branch_name: str,
        existing_run: RunRecord | None,
        pr: PullRequestInfo | None,
    ) -> tuple[Path, str]:
        if existing_run is not None and existing_run.worktree_path:
            wt = Path(existing_run.worktree_path)
            if wt.is_dir():
                wt_head = self.sandbox.get_head_sha(wt)
                if pr is None or not pr.head_sha or wt_head == pr.head_sha:
                    base = existing_run.base_sha or self.sandbox.resolve_base_sha(
                        wt, spec.target_branch
                    )
                    return wt, base
        return self.sandbox.checkout_existing_branch(spec.id, branch_name, spec.target_branch)

    def _render_spec_pr_body(
        self,
        *,
        spec: SpecContract,
        spec_sha: str,
        dispatch_host: str | None,
        dispatch_rounds: int,
        coding_ms: int,
        lessons_used: list[str],
        review_profile: str | None,
        verify_profile: str | None,
    ) -> str:
        base_body = (
            f"Autonomous Pull Request for **{spec.id}** (`{spec.kind.value}`).\n\n"
            f"Target branch: `{spec.target_branch}`"
        )
        metadata = PRMetadata(
            spec_id=spec.id,
            spec_sha=spec_sha,
            owner=spec.owner,
            dispatch_host=dispatch_host,
            dispatch_rounds=dispatch_rounds,
            coding_ms=coding_ms,
            lessons_used=list(lessons_used),
            review_profile=review_profile,
            verify_profile=verify_profile,
        )
        return embed_pr_metadata(base_body, metadata)

    def _ensure_target_branch_ready(self, spec: SpecContract, run: RunRecord) -> str | None:
        """Provision integration branch when needed and verify cross-branch ancestor invariants."""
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
                    return (
                        f"Failed to provision integration branch {spec.target_branch!r} "
                        f"from {effective_base!r}: {exc}"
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
                    return (
                        f"Protected target branch {spec.target_branch!r} does not exist "
                        "and cannot be auto-provisioned."
                    )
                return (
                    f"Target branch {spec.target_branch!r} does not exist and has no "
                    "base_branch or active Promotion Spec to provision from."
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
                        return (
                            f"Integration branch {spec.target_branch!r} does not contain "
                            f"merged dependency {dep_id} ({dep_sha[:8]}) from "
                            f"{parent_branch!r}; sync {parent_branch!r} into "
                            f"{spec.target_branch!r} before retrying."
                        )
        return None

    def _safe_get_pr(
        self, branch_name: str, pr_number: int | None = None
    ) -> PullRequestInfo | None:
        try:
            return self.host.get_pull_request(branch_name=branch_name, pr_number=pr_number)
        except Exception:
            return None

    def _safe_report_worktree_status(
        self,
        worktree_path: Path,
        *,
        status: str,
        comment: str = "",
        needs_attention: bool = False,
    ) -> None:
        with contextlib.suppress(Exception):
            self.sandbox.report_worktree_status(
                worktree_path,
                status=status,
                comment=comment,
                needs_attention=needs_attention,
            )

    def _safe_attach_worktree_reference(
        self,
        worktree_path: Path,
        *,
        url: str,
        kind: str = "pull_request",
    ) -> None:
        with contextlib.suppress(Exception):
            self.sandbox.attach_worktree_reference(worktree_path, url=url, kind=kind)

    def _safe_worktree_metadata(self, worktree_path: Path) -> dict[str, str]:
        try:
            meta = self.sandbox.get_worktree_metadata(worktree_path)
            return dict(meta) if isinstance(meta, dict) else {}
        except Exception:
            return {}

    def _safe_set_commit_status(
        self,
        *,
        sha: str,
        state: str,
        context: str,
        description: str = "",
        target_url: str | None = None,
    ) -> None:
        if not sha:
            return
        with contextlib.suppress(Exception):
            self.host.set_commit_status(
                sha=sha,
                state=state,
                context=context,
                description=description,
                target_url=target_url,
            )

    def _finalize_control_plane_archive(self, spec_id: str) -> None:
        """Clear `fc/state` envelope and push control-plane archive commit when enabled."""
        channel = self._active_handoff_channel()
        if channel is not None:
            channel.clear_envelope(self.project_id, spec_id)
        if self.control_plane_syncer is not None:
            self.control_plane_syncer.commit_and_push_archive(
                spec_id,
                specs_root=self.spec_store.specs_root,
            )

    def _pause_for_approval_or_checks(
        self,
        spec: SpecContract,
        run: RunRecord,
        pr: PullRequestInfo,
        *,
        is_promotion: bool = False,
    ) -> RunRecord:
        prefix = "promotion " if is_promotion else ""
        if self.config.is_protected_branch(spec.target_branch):
            reason = (
                f"All {prefix}checks and AI review passed; awaiting human PR approval on "
                f"protected branch {spec.target_branch!r} (PR #{pr.number})."
            )
            suggested_cli = f"forgecruise pr approve {spec.id}{self._cli_flag}"
        else:
            reason = (
                f"Waiting for CI checks to pass on {spec.target_branch!r} "
                f"(PR #{pr.number}, checks={pr.checks_status.value})."
            )
            suggested_cli = f"forgecruise run once --spec {spec.id}{self._cli_flag}"
        return self._pause_needs_human(
            spec=spec,
            run=run,
            gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
            reason=reason,
            suggested_cli=suggested_cli,
            publish_handoff_stage=HandoffStage.CONVERGE,
        )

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
        publish_handoff_stage: HandoffStage | None = None,
    ) -> tuple[RunRecord, bool]:
        lesson_ids = [lesson.id for lesson in active_lessons]
        effective_runner = runner or self.runner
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
                publish_handoff_stage=publish_handoff_stage,
                error_excerpt=str(exc),
            )
            return paused, False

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
        return run, True

    def _pause_needs_human(
        self,
        *,
        spec: SpecContract,
        run: RunRecord,
        gate: NeedsHumanGate,
        reason: str,
        suggested_cli: str,
        publish_handoff_stage: HandoffStage | None = None,
        error_excerpt: str = "",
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
        if paused.worktree_path:
            self._safe_report_worktree_status(
                Path(paused.worktree_path),
                status="needs_human",
                comment=reason,
                needs_attention=True,
            )

        channel = self._active_handoff_channel()
        if channel is not None and publish_handoff_stage is not None:
            channel.publish_envelope(
                HandoffEnvelope(
                    project_id=self.project_id,
                    spec_id=spec.id,
                    spec_sha=compute_spec_sha(spec),
                    owner=spec.owner,
                    executor_host=self.config.resolved_host_id(),
                    stage=publish_handoff_stage,
                    state=HandoffState.NEEDS_HUMAN,
                    gate=gate,
                    reason=reason,
                    error_excerpt=_excerpt(error_excerpt, limit=1200),
                    branch_name=paused.branch_name,
                    pr_number=paused.pr_number,
                    pr_url=paused.pr_url,
                    head_sha=paused.head_sha,
                    dispatch_rounds=paused.autofix_round,
                    coding_ms=paused.coding_ms,
                    lessons_used=list(paused.lessons_used),
                    ade_provider=paused.ade_provider,
                    ade_workspace_ref=paused.ade_workspace_ref,
                    ade_session_ref=paused.coding_session_ref,
                )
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
        self._finalize_control_plane_archive(spec.id)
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
                publish_handoff_stage=HandoffStage.CONVERGE,
                error_excerpt=str(exc),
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
            self._safe_report_worktree_status(wt, status="completed", comment=merged_summary)
            self.sandbox.cleanup_worktree(wt)

        self.spec_store.archive_spec(spec.id)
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
        self._finalize_control_plane_archive(spec.id)
        self.store.append_event(
            "run.merged",
            f"Merged {spec.id} into {spec.target_branch} ({merge_sha[:8]}).",
            spec_id=spec.id,
            run_id=run.id,
            payload={"merge_sha": merge_sha, "pr_number": pr.number},
        )
        return finished
