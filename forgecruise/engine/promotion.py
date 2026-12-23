"""Integration-branch Promotion Spec convergence, drift sync, and landing pipeline."""

from __future__ import annotations

import threading

from forgecruise.engine.merge_gate import _MergeGateMixin
from forgecruise.engine.types import (
    _excerpt,
    _format_verify_failure,
    _normalize_verify_failure_fingerprint,
    _step_id,
)
from forgecruise.models import (
    BaseSyncStrategy,
    CheckStatus,
    HandoffStage,
    NeedsHumanGate,
    ReviewFinding,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecStatus,
    StepKind,
    StepStatus,
    TimelineStep,
    utc_now_iso,
)
from forgecruise.review import (
    build_issue_ledger,
    evaluate_convergence_progress,
    normalize_finding_fingerprint,
)
from forgecruise.workspace import WorkspaceError


class _PromotionMixin(_MergeGateMixin):
    """Promotion Spec lifecycle validating integration branches prior to main landing."""

    def execute_promotion(
        self,
        spec: SpecContract,
        *,
        claimed_run: RunRecord | None = None,
        stop_event: threading.Event | None = None,
    ) -> RunRecord:
        """Promote `spec.promote_from` -> `spec.target_branch` with aggregate audit & review."""
        if not spec.promote_from:
            raise ValueError(f"Spec {spec.id} is not a Promotion Spec (promote_from is unset)")

        source_branch = spec.promote_from
        target_branch = spec.target_branch
        original_spec_raw = self.spec_store.resolve_spec_path(spec).read_text(encoding="utf-8")
        max_rounds = self.config.max_autofix_rounds if self.config.promotion_autofix else 0
        executor_host = self.config.resolved_host_id()
        handoff_stage = HandoffStage.CONVERGE

        if claimed_run is not None:
            run = claimed_run
        else:
            run_id = self.store.next_run_id()
            self.sync_specs()

            run = RunRecord(
                id=run_id,
                spec_id=spec.id,
                phase=RunPhase.VERIFYING,
                stage=RunStage.CONVERGE,
                branch_name=source_branch,
                target_branch=target_branch,
                max_autofix_rounds=max_rounds,
                executor_host=executor_host,
                lessons_used=[],
            )
            self.store.create_run(run)
            self.store.append_event(
                "run.started",
                (
                    f"Started promotion run {run.id} for {spec.id} "
                    f"({source_branch} -> {target_branch})."
                ),
                spec_id=spec.id,
                run_id=run.id,
                payload={
                    "branch": source_branch,
                    "target_branch": target_branch,
                    "promotion": True,
                },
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
                handoff_stage=handoff_stage,
                error_excerpt=_excerpt(str(exc)),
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
                handoff_stage=handoff_stage,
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
                handoff_stage=handoff_stage,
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
                handoff_stage=handoff_stage,
                error_excerpt=_excerpt(str(exc)),
            )

        wt_meta = self._safe_get_worktree_metadata(worktree_path)
        run = self.store.update_run(
            run.model_copy(
                update={
                    "worktree_path": str(worktree_path),
                    "base_sha": merge_base_sha,
                    "head_sha": head_sha,
                    "ade_provider": wt_meta.get("ade_provider") or run.ade_provider,
                    "ade_workspace_ref": wt_meta.get("ade_workspace_ref") or run.ade_workspace_ref,
                    "coding_session_ref": wt_meta.get("ade_session_ref") or run.coding_session_ref,
                }
            )
        )
        self._safe_report_worktree_status(
            worktree_path,
            status="in_progress",
            comment=f"Promotion started for {spec.id} ({source_branch} -> {target_branch}).",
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
        last_verify_failure_fingerprint: str | None = None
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
                    handoff_stage=handoff_stage,
                    error_excerpt=boundary.reason,
                )

            # Optional base_sync_strategy == merge_base: merge target_branch into promote_from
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
                        handoff_stage=handoff_stage,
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
                            handoff_stage=handoff_stage,
                            error_excerpt=boundary.reason,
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
                    handoff_stage=handoff_stage,
                    error_excerpt=_excerpt(str(exc)),
                )
            self._safe_attach_worktree_reference(worktree_path, url=pr.url)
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
                conflict_reason = (
                    f"Promotion PR #{pr.number} has a Git merge conflict with {target_branch}."
                )
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=conflict_reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=conflict_reason,
                )

            # Holistic 0-Lessons Independent Review (when integration_review is enabled)
            if spec.integration_review:
                run = self._set_run_phase(run, RunPhase.IN_REVIEW)
                self._safe_report_worktree_status(
                    worktree_path,
                    status="in_review",
                    comment=f"Holistic promotion review round {round_num}.",
                )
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
                        handoff_stage=handoff_stage,
                        error_excerpt=_excerpt(str(exc)),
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
                                handoff_stage=handoff_stage,
                                error_excerpt=_excerpt(convergence_reason),
                            )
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
                            handoff_stage=handoff_stage,
                            error_excerpt=_excerpt(reason),
                        )
                    if stop_event is not None and stop_event.is_set():
                        shutdown_reason = (
                            f"Graceful shutdown requested before starting promotion Auto-Fix "
                            f"round {round_num + 1} for {spec.id}."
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
                        original_spec_raw=original_spec_raw,
                        immutability_spec=spec,
                        runner=self.converge_runner,
                        session_ref=run.coding_session_ref,
                        handoff_stage=handoff_stage,
                        stop_event=stop_event,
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
                    handoff_stage=handoff_stage,
                    error_excerpt=recheck.reason,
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
            remote_ci_log = (
                self._fetch_remote_ci_log(refreshed_pr, fallback_head_sha=head_sha)
                if not verify_ok
                else ""
            )
            failure_log = (
                _format_verify_failure(cmd_res, refreshed_pr, remote_ci_log=remote_ci_log)
                if not verify_ok
                else ""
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
                        "output_excerpt": _excerpt(
                            failure_log if not verify_ok else cmd_res.combined_output
                        ),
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
                conflict_reason = (
                    f"Promotion PR #{refreshed_pr.number} has merge conflicts with {target_branch}."
                )
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=conflict_reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=conflict_reason,
                )

            if not verify_ok:
                verify_fingerprint = _normalize_verify_failure_fingerprint(failure_log)
                if (
                    verify_fingerprint
                    and last_verify_failure_fingerprint is not None
                    and verify_fingerprint == last_verify_failure_fingerprint
                ):
                    reason = (
                        "Promotion verify stagnation guard tripped: identical "
                        f"verification/CI failure repeated across consecutive rounds "
                        f"(round {round_num}, fingerprint={verify_fingerprint[:12]})."
                    )
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=reason,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        handoff_stage=handoff_stage,
                        error_excerpt=_excerpt(failure_log),
                    )
                last_verify_failure_fingerprint = verify_fingerprint or None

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
                        handoff_stage=handoff_stage,
                        error_excerpt=_excerpt(failure_log),
                    )
                if stop_event is not None and stop_event.is_set():
                    shutdown_reason = (
                        f"Graceful shutdown requested before starting promotion verify "
                        f"Auto-Fix round {round_num + 1} for {spec.id}."
                    )
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=shutdown_reason,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        handoff_stage=handoff_stage,
                        error_excerpt=_excerpt(failure_log or shutdown_reason),
                    )
                round_num += 1
                run = self.store.update_run(run.model_copy(update={"lessons_used": lesson_ids}))
                before_verify_autofix_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
                run, ok = self._execute_autofix_round(
                    spec=envelope_spec,
                    run=run,
                    worktree_path=worktree_path,
                    base_sha=merge_base_sha,
                    round_num=round_num,
                    active_lessons=active_lessons,
                    prior_findings=[],
                    verify_failure_output=failure_log,
                    original_spec_raw=original_spec_raw,
                    immutability_spec=spec,
                    runner=self.converge_runner,
                    session_ref=run.coding_session_ref,
                    handoff_stage=handoff_stage,
                    stop_event=stop_event,
                )
                if not ok:
                    return run
                after_verify_autofix_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
                if after_verify_autofix_snapshot == before_verify_autofix_snapshot:
                    reason = (
                        f"Promotion verify stagnation guard tripped: Auto-Fix round "
                        f"{round_num} made zero worktree changes after verification "
                        f"failure ({verify_cmd})."
                    )
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=reason,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        handoff_stage=handoff_stage,
                        error_excerpt=_excerpt(failure_log),
                    )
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
                    handoff_stage=handoff_stage,
                )

            return self._complete_merge(spec, run, refreshed_pr)
