"""Stage 2 (Converge) checkout, PR sync, and bounded independent review/autofix loop."""

from __future__ import annotations

import threading
from pathlib import Path

from forgecruise.config import WorkerRole
from forgecruise.engine.merge_gate import _ConvergeVerifyState
from forgecruise.engine.promotion import _PromotionMixin
from forgecruise.engine.types import _excerpt, _normalize_worker_role, _step_id
from forgecruise.handoff import ClaimConflictError, HandoffError
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    Lesson,
    NeedsHumanGate,
    PullRequestInfo,
    PullRequestMetadata,
    PullRequestState,
    ReviewFinding,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    StepKind,
    StepStatus,
    TimelineStep,
    compute_spec_sha,
    utc_now_iso,
)
from forgecruise.review import (
    build_issue_ledger,
    evaluate_convergence_progress,
    normalize_finding_fingerprint,
)
from forgecruise.workspace import WorkspaceError


class _ConvergeMixin(_PromotionMixin):
    """Stage 2 Converge loop driving zero-lessons review and bounded autofix."""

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
        _existing_run: RunRecord | None = None,
        _existing_worktree: Path | None = None,
        _existing_base_sha: str | None = None,
        _existing_reviewed_head_sha: str | None = None,
    ) -> RunRecord:
        """Execute Stage 2 outer governance loop (Verify/Review -> CI -> Approval -> Merge)."""
        if spec.is_promotion:
            return self.execute_promotion(
                spec,
                claimed_run=claimed_run or _existing_run,
                stop_event=stop_event,
            )

        effective_role = _normalize_worker_role(worker_role, self.config.worker_role)
        executor_host = self.config.resolved_host_id()
        handoff_stage = HandoffStage.CONVERGE

        resolved_handoff = handoff
        if resolved_handoff is None and self._handoff_enabled():
            assert self.handoff_channel is not None
            try:
                resolved_handoff = self.handoff_channel.get_envelope(
                    self._channel_project_id(),
                    spec.id,
                    pull_first=False,
                )
            except HandoffError:
                resolved_handoff = None

        branch_name = (
            resolved_handoff.branch_name
            if resolved_handoff is not None and resolved_handoff.branch_name
            else (pr.branch_name if pr is not None else f"fc/{spec.id}-{spec.slug}")
        )
        original_spec_raw = self.spec_store.resolve_spec_path(spec).read_text(encoding="utf-8")
        current_spec_sha = compute_spec_sha(spec)
        resolved_lessons = (
            list(active_lessons) if active_lessons is not None else self._lesson_provider(spec)
        )

        if _existing_run is not None:
            run = _existing_run
        else:
            imported_coding_ms = resolved_handoff.coding_ms if resolved_handoff is not None else 0
            imported_lessons = list(
                dict.fromkeys(
                    [
                        *(resolved_handoff.lessons_used if resolved_handoff is not None else []),
                        *[lesson.id for lesson in resolved_lessons],
                    ]
                )
            )
            resolved_pr_number = (
                pr.number
                if pr is not None
                else (resolved_handoff.pr_number if resolved_handoff is not None else None)
            )
            resolved_pr_url = (
                pr.url
                if pr is not None
                else (resolved_handoff.pr_url if resolved_handoff is not None else None)
            )
            resolved_head_sha = (
                pr.head_sha
                if pr is not None
                else (resolved_handoff.head_sha if resolved_handoff is not None else None)
            )
            if claimed_run is not None:
                run = self.store.update_run(
                    claimed_run.model_copy(
                        update={
                            "phase": RunPhase.IN_REVIEW,
                            "stage": RunStage.CONVERGE,
                            "branch_name": branch_name,
                            "pr_number": resolved_pr_number,
                            "pr_url": resolved_pr_url,
                            "head_sha": resolved_head_sha,
                            "ade_provider": (
                                resolved_handoff.ade_provider
                                if resolved_handoff
                                else claimed_run.ade_provider
                            ),
                            "ade_workspace_ref": (
                                resolved_handoff.ade_workspace_ref
                                if resolved_handoff
                                else claimed_run.ade_workspace_ref
                            ),
                            "coding_session_ref": (
                                resolved_handoff.ade_session_ref
                                if resolved_handoff
                                else claimed_run.coding_session_ref
                            ),
                            "lessons_used": imported_lessons,
                            "coding_ms": imported_coding_ms,
                        }
                    )
                )
            else:
                run = RunRecord(
                    id=self.store.next_run_id(),
                    spec_id=spec.id,
                    phase=RunPhase.IN_REVIEW,
                    stage=RunStage.CONVERGE,
                    branch_name=branch_name,
                    target_branch=spec.target_branch,
                    pr_number=resolved_pr_number,
                    pr_url=resolved_pr_url,
                    head_sha=resolved_head_sha,
                    max_autofix_rounds=self.config.max_autofix_rounds,
                    executor_host=executor_host,
                    ade_provider=resolved_handoff.ade_provider if resolved_handoff else None,
                    ade_workspace_ref=(
                        resolved_handoff.ade_workspace_ref if resolved_handoff else None
                    ),
                    coding_session_ref=(
                        resolved_handoff.ade_session_ref if resolved_handoff else None
                    ),
                    lessons_used=imported_lessons,
                    coding_ms=imported_coding_ms,
                )
                self.store.create_run(run)
                self.store.append_event(
                    "run.started",
                    f"Started converge run {run.id} for {spec.id}.",
                    spec_id=spec.id,
                    run_id=run.id,
                    payload={
                        "stage": RunStage.CONVERGE.value,
                        "branch": branch_name,
                        "pr_number": run.pr_number,
                        "executor_host": executor_host,
                        "imported_coding_ms": imported_coding_ms,
                        "lessons": imported_lessons,
                    },
                )

        # 1. Verify spec_sha matches synced Spec contract (halt cleanly on contract drift)
        if (
            resolved_handoff is not None
            and resolved_handoff.spec_sha
            and resolved_handoff.spec_sha != current_spec_sha
        ):
            drift_reason = (
                f"Spec contract drift detected before converge for {spec.id}: "
                f"handoff spec_sha ({resolved_handoff.spec_sha[:12]}) does not match "
                f"synced Spec contract ({current_spec_sha[:12]})."
            )
            return self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=drift_reason,
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                handoff_stage=handoff_stage,
                error_excerpt=drift_reason,
            )

        # 2. Claim Converge ownership on fc/state when enabled
        if self._handoff_enabled():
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
                pr_number=run.pr_number,
                pr_url=run.pr_url,
                head_sha=run.head_sha,
                reviewed_head_sha=(
                    resolved_handoff.reviewed_head_sha if resolved_handoff is not None else None
                ),
                review_profile=(
                    resolved_handoff.review_profile if resolved_handoff is not None else None
                ),
                verify_profile=(
                    resolved_handoff.verify_profile if resolved_handoff is not None else None
                ),
                dispatch_rounds=(
                    resolved_handoff.dispatch_rounds if resolved_handoff is not None else 0
                ),
                coding_ms=run.coding_ms,
                local_review_ms=(
                    resolved_handoff.local_review_ms if resolved_handoff is not None else 0
                ),
                lessons_used=list(run.lessons_used),
                ade_provider=run.ade_provider,
                ade_workspace_ref=run.ade_workspace_ref,
                ade_session_ref=run.coding_session_ref,
            )
            try:
                self.handoff_channel.claim_spec(converge_claim, allow_same_host_reclaim=True)
            except ClaimConflictError:
                if _existing_worktree is not None:
                    self.sandbox.cleanup_worktree(_existing_worktree)
                if _existing_run is None:
                    self.store.update_run(
                        run.model_copy(
                            update={
                                "phase": RunPhase.ABORTED,
                                "status_reason": "Skipped converge due to concurrent claim.",
                                "finished_at": utc_now_iso(),
                            }
                        )
                    )
                else:
                    self.store.update_run(
                        run.model_copy(
                            update={
                                "stage": RunStage.DISPATCH,
                                "status_reason": (
                                    "Dispatched and handed off to concurrent Converge worker."
                                ),
                                "finished_at": utc_now_iso(),
                            }
                        )
                    )
                    self.store.append_event(
                        "run.handed_off",
                        (
                            f"Dispatched {spec.id} and handed off to concurrent Converge worker "
                            f"({run.head_sha[:8] if run.head_sha else 'unknown'})."
                        ),
                        spec_id=spec.id,
                        run_id=run.id,
                        payload={
                            "branch": branch_name,
                            "head_sha": run.head_sha,
                            "pr_number": run.pr_number,
                            "pr_url": run.pr_url,
                        },
                    )
                raise

        # 3. Checkout fc/<ID>-<slug> into a fresh worktree (or reuse same-host worktree)
        if _existing_worktree is not None and _existing_base_sha is not None:
            worktree_path = _existing_worktree
            base_sha = _existing_base_sha
            head_sha = self.sandbox.get_head_sha(worktree_path)
            checked_out_fresh = False
        else:
            self._fetch_target_origin()
            self._sync_local_target_branch_from_origin(spec.target_branch)
            try:
                worktree_path, base_sha = self.sandbox.checkout_existing_branch(
                    spec.id, branch_name, spec.target_branch
                )
            except WorkspaceError as exc:
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=str(exc),
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=_excerpt(str(exc)),
                )
            head_sha = self.sandbox.get_head_sha(worktree_path)
            wt_meta = self._safe_get_worktree_metadata(worktree_path)
            run = self.store.update_run(
                run.model_copy(
                    update={
                        "worktree_path": str(worktree_path),
                        "base_sha": base_sha,
                        "head_sha": head_sha,
                        "ade_provider": run.ade_provider or wt_meta.get("ade_provider"),
                        "ade_workspace_ref": (
                            run.ade_workspace_ref or wt_meta.get("ade_workspace_ref")
                        ),
                        "coding_session_ref": (
                            run.coding_session_ref or wt_meta.get("ade_session_ref")
                        ),
                    }
                )
            )
            checked_out_fresh = True

        # 4. Zero-trust path boundary check on checked-out branch
        boundary = self.check_worktree_paths(spec, worktree_path, base_sha=base_sha)
        if checked_out_fresh or not boundary.passed:
            self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=run.autofix_round,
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
        self._persist_run_evidence(
            spec,
            run,
            diff_stats=self._collect_diff_stats(worktree_path, base_sha, spec),
        )
        if not boundary.passed:
            return self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                reason=boundary.reason,
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                handoff_stage=handoff_stage,
                error_excerpt=boundary.reason,
            )

        # 5. Ensure Bot PR exists (critical for `shared_bot` mode and resumed manual pushes)
        current_pr = (
            (
                self.host.get_pull_request(
                    branch_name=branch_name,
                    pr_number=pr.number if pr is not None else run.pr_number,
                )
                if checked_out_fresh
                else None
            )
            or pr
            or self.host.get_pull_request(
                branch_name=branch_name,
                pr_number=run.pr_number,
            )
        )
        if current_pr is not None and current_pr.state == PullRequestState.MERGED:
            return self._record_external_merge(spec, run, current_pr)

        if current_pr is None or current_pr.head_sha != head_sha:
            pr_meta = PullRequestMetadata(
                spec_id=spec.id,
                spec_sha=current_spec_sha,
                owner=spec.owner,
                dispatch_host=(
                    resolved_handoff.executor_host
                    if resolved_handoff is not None
                    else executor_host
                ),
                dispatch_rounds=(
                    resolved_handoff.dispatch_rounds if resolved_handoff is not None else 0
                ),
                coding_ms=run.coding_ms,
                lessons_used=list(run.lessons_used),
                review_profile=self._resolve_review_profile(stage="converge"),
                verify_profile=self._resolve_verify_profile(spec, stage="converge"),
            )
            diff_text = self.sandbox.get_diff(worktree_path, base_sha)
            diff_stats = self._collect_diff_stats(
                worktree_path, base_sha, spec, diff_text=diff_text
            )
            structural_for_pr = self._collect_structural_diff(
                run.model_copy(update={"base_sha": base_sha, "head_sha": head_sha}),
                worktree_path=worktree_path,
                changed_files=[s.path for s in diff_stats] or run.changed_files,
            )
            brief_for_pr = self._persist_run_evidence(
                spec,
                run,
                diff_stats=diff_stats,
                structural_diff=structural_for_pr,
                worktree_path=worktree_path,
            )
            pr_body = self._render_pr_body(
                spec,
                pr_meta,
                brief=brief_for_pr,
                diff_stats=diff_stats,
                structural_diff=structural_for_pr,
            )
            try:
                current_pr = self.host.ensure_pull_request(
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
                        round_num=run.autofix_round,
                        kind=StepKind.PR_SYNC,
                        status=StepStatus.FAILED,
                        summary=f"Failed to synchronize Converge PR: {exc}",
                        finished_at=utc_now_iso(),
                    )
                )
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=f"Failed to synchronize Converge PR: {exc}",
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=_excerpt(str(exc)),
                )
            self._safe_attach_worktree_reference(worktree_path, url=current_pr.url)
            self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=run.autofix_round,
                    kind=StepKind.PR_SYNC,
                    status=StepStatus.PASSED if current_pr.mergeable else StepStatus.FAILED,
                    summary=f"Synchronized PR #{current_pr.number} at {head_sha[:8]}",
                    diff_excerpt=_excerpt(diff_text),
                    finished_at=utc_now_iso(),
                )
            )
        else:
            self._safe_attach_worktree_reference(worktree_path, url=current_pr.url)

        run = self.store.update_run(
            run.model_copy(
                update={
                    "head_sha": head_sha,
                    "pr_number": current_pr.number,
                    "pr_url": current_pr.url,
                    "pr_approved": current_pr.approved,
                }
            )
        )
        if not current_pr.mergeable:
            conflict_msg = (
                f"PR #{current_pr.number} has a Git merge conflict with {spec.target_branch}."
            )
            return self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=conflict_msg,
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                handoff_stage=handoff_stage,
                error_excerpt=conflict_msg,
            )

        # 6. Zero redundant work in single-host mode when head & stage profiles match
        converge_review_profile = self._resolve_review_profile(stage="converge")
        converge_verify_profile = self._resolve_verify_profile(spec, stage="converge")
        same_host_verified = (
            effective_role == WorkerRole.ALL
            and resolved_handoff is not None
            and resolved_handoff.executor_host == executor_host
            and resolved_handoff.reviewed_head_sha is not None
            and resolved_handoff.reviewed_head_sha == head_sha
            and resolved_handoff.review_profile == converge_review_profile
            and resolved_handoff.verify_profile == converge_verify_profile
            and self.converge_review_runner is self.review_runner
        )

        # 7. Bounded Outer Converge Loop: Authoritative Review -> Authoritative Verify + CI -> Merge
        converge_round = 0
        step_round = run.autofix_round
        prev_head_sha: str | None = _existing_reviewed_head_sha if same_host_verified else None
        frozen_ledger: list[ReviewFinding] = []
        round_blocking_counts: list[int] = []
        round_fingerprints: list[set[str]] = []
        last_verify_failure_fingerprint: str | None = None
        converge_verify_cmd = self._resolve_verify_cmd(spec, stage="converge")
        skip_local_review_and_verify = same_host_verified

        while True:
            self._enforce_spec_immutability(spec, original_spec_raw)

            if converge_round > 0:
                skip_local_review_and_verify = False
                boundary = self.check_worktree_paths(spec, worktree_path, base_sha=base_sha)
                self.store.add_step(
                    TimelineStep(
                        id=_step_id(),
                        run_id=run.id,
                        round_num=step_round,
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
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                        reason=boundary.reason,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        handoff_stage=handoff_stage,
                        error_excerpt=boundary.reason,
                    )

                commit_msg = (
                    f"fix: address converge review and verification feedback "
                    f"(round {converge_round})"
                )
                head_sha = self.sandbox.commit_all(worktree_path, commit_msg)
                diff_text = self.sandbox.get_diff(worktree_path, base_sha)
                diff_stats = self._collect_diff_stats(
                    worktree_path, base_sha, spec, diff_text=diff_text
                )
                structural_for_pr = self._collect_structural_diff(
                    run.model_copy(update={"base_sha": base_sha, "head_sha": head_sha}),
                    worktree_path=worktree_path,
                    changed_files=[s.path for s in diff_stats] or run.changed_files,
                )
                brief_for_pr = self._persist_run_evidence(
                    spec,
                    run,
                    diff_stats=diff_stats,
                    structural_diff=structural_for_pr,
                    worktree_path=worktree_path,
                )
                pr_meta = PullRequestMetadata(
                    spec_id=spec.id,
                    spec_sha=current_spec_sha,
                    owner=spec.owner,
                    dispatch_host=(
                        resolved_handoff.executor_host
                        if resolved_handoff is not None
                        else executor_host
                    ),
                    dispatch_rounds=(
                        resolved_handoff.dispatch_rounds if resolved_handoff is not None else 0
                    ),
                    coding_ms=run.coding_ms,
                    lessons_used=list(run.lessons_used),
                    review_profile=converge_review_profile,
                    verify_profile=converge_verify_profile,
                )
                try:
                    current_pr = self.host.ensure_pull_request(
                        spec=spec,
                        branch_name=branch_name,
                        target_branch=spec.target_branch,
                        head_sha=head_sha,
                        body=self._render_pr_body(
                            spec,
                            pr_meta,
                            brief=brief_for_pr,
                            diff_stats=diff_stats,
                            structural_diff=structural_for_pr,
                        ),
                    )
                    if isinstance(self.host, LocalGitAdapter) and self._handoff_enabled():
                        self._push_target_branch_to_origin(worktree_path, branch_name, force=True)
                except Exception as exc:
                    self.store.add_step(
                        TimelineStep(
                            id=_step_id(),
                            run_id=run.id,
                            round_num=step_round,
                            kind=StepKind.PR_SYNC,
                            status=StepStatus.FAILED,
                            summary=f"Failed to synchronize Converge PR: {exc}",
                            finished_at=utc_now_iso(),
                        )
                    )
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=f"Failed to synchronize Converge PR: {exc}",
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        handoff_stage=handoff_stage,
                        error_excerpt=_excerpt(str(exc)),
                    )
                self._safe_attach_worktree_reference(worktree_path, url=current_pr.url)
                self.store.add_step(
                    TimelineStep(
                        id=_step_id(),
                        run_id=run.id,
                        round_num=step_round,
                        kind=StepKind.PR_SYNC,
                        status=StepStatus.PASSED if current_pr.mergeable else StepStatus.FAILED,
                        summary=f"Synchronized PR #{current_pr.number} at {head_sha[:8]}",
                        diff_excerpt=_excerpt(diff_text),
                        finished_at=utc_now_iso(),
                    )
                )
                run = self.store.update_run(
                    run.model_copy(
                        update={
                            "head_sha": head_sha,
                            "pr_number": current_pr.number,
                            "pr_url": current_pr.url,
                            "pr_approved": current_pr.approved,
                        }
                    )
                )
                if not current_pr.mergeable:
                    conflict_msg = (
                        f"PR #{current_pr.number} has a Git merge conflict "
                        f"with {spec.target_branch}."
                    )
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=conflict_msg,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        handoff_stage=handoff_stage,
                        error_excerpt=conflict_msg,
                    )

            # Authoritative 0-Lessons Review (skipped ONLY on verified same-host fast path)
            if not skip_local_review_and_verify:
                run = self._set_run_phase(run, RunPhase.IN_REVIEW)
                self._safe_report_worktree_status(
                    worktree_path,
                    status="in_review",
                    comment=f"Converge authoritative review round {converge_round}.",
                )
                review_step = self.store.add_step(
                    TimelineStep(
                        id=_step_id(),
                        run_id=run.id,
                        round_num=step_round,
                        kind=StepKind.REVIEW,
                        status=StepStatus.RUNNING,
                        summary=f"Dispatching Independent Reviewer (round {converge_round})",
                        lessons_injected=[],
                    )
                )
                diff_text = self.sandbox.get_diff(worktree_path, base_sha)
                try:
                    review_res = self._run_convergent_review(
                        run_id=run.id,
                        spec=spec,
                        worktree_path=worktree_path,
                        base_sha=base_sha,
                        head_sha=head_sha,
                        round_num=converge_round,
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
                                "summary": f"Independent review failed: {exc}",
                                "finished_at": utc_now_iso(),
                            }
                        )
                    )
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=f"Independent review failed: {exc}",
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        handoff_stage=handoff_stage,
                        error_excerpt=_excerpt(str(exc)),
                    )

                persisted_findings = (
                    [
                        item.model_copy(
                            update={
                                "id": f"{run.id}-c{converge_round}-f{idx}",
                                "round_num": step_round,
                            }
                        )
                        for idx, item in enumerate(review_res.findings, start=1)
                    ]
                    if step_round != converge_round
                    else review_res.findings
                )
                self.store.add_findings(persisted_findings)
                self.host.post_comment(
                    pr_number=current_pr.number,
                    body=f"[Round {converge_round} Independent Review] {review_res.summary}",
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

                blocking = build_issue_ledger(persisted_findings)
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
                                handoff_stage=handoff_stage,
                                error_excerpt=_excerpt(convergence_reason),
                            )
                    if converge_round >= self.config.max_autofix_rounds:
                        titles = ", ".join(item.title for item in blocking[:3])
                        reason = (
                            f"Circuit breaker tripped after {converge_round} autofix round(s); "
                            f"unresolved review findings: {titles}"
                        )
                        return self._pause_needs_human(
                            spec=spec,
                            run=run,
                            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                            reason=reason,
                            suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                            handoff_stage=handoff_stage,
                            error_excerpt=_excerpt(reason),
                        )
                    if stop_event is not None and stop_event.is_set():
                        shutdown_reason = (
                            f"Graceful shutdown requested before starting Auto-Fix round "
                            f"{step_round + 1} for {spec.id}."
                        )
                        return self._pause_needs_human(
                            spec=spec,
                            run=run,
                            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                            reason=shutdown_reason,
                            suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                            handoff_stage=handoff_stage,
                            error_excerpt=_excerpt(shutdown_reason),
                        )
                    converge_round += 1
                    step_round += 1
                    run, ok = self._execute_autofix_round(
                        spec=spec,
                        run=run,
                        worktree_path=worktree_path,
                        base_sha=base_sha,
                        round_num=step_round,
                        active_lessons=resolved_lessons,
                        prior_findings=blocking,
                        verify_failure_output="",
                        original_spec_raw=original_spec_raw,
                        runner=self.converge_runner,
                        session_ref=run.coding_session_ref,
                        handoff_stage=handoff_stage,
                        stop_event=stop_event,
                    )
                    if not ok:
                        return run
                    continue

            finished_run, gate_state = self._run_converge_verify_and_merge_gate(
                spec=spec,
                state=_ConvergeVerifyState(
                    run=run,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    prev_head_sha=prev_head_sha,
                    converge_round=converge_round,
                    step_round=step_round,
                    last_verify_failure_fingerprint=last_verify_failure_fingerprint,
                ),
                worktree_path=worktree_path,
                branch_name=branch_name,
                current_pr=current_pr,
                converge_verify_cmd=converge_verify_cmd,
                resolved_lessons=resolved_lessons,
                original_spec_raw=original_spec_raw,
                handoff_stage=handoff_stage,
                skip_local_review_and_verify=skip_local_review_and_verify,
                has_existing_run=_existing_run is not None,
                stop_event=stop_event,
            )
            if finished_run is not None:
                return finished_run
            run = gate_state.run
            base_sha = gate_state.base_sha
            head_sha = gate_state.head_sha
            prev_head_sha = gate_state.prev_head_sha
            converge_round = gate_state.converge_round
            step_round = gate_state.step_round
            last_verify_failure_fingerprint = gate_state.last_verify_failure_fingerprint
            continue
