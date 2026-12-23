"""Stage 1 (Dispatch) inner coding, path-guard, local review, and handoff loop."""

from __future__ import annotations

import threading

from forgecruise.engine.selector import _SelectorMixin
from forgecruise.engine.types import (
    PathBoundaryViolationError,
    _DispatchOutcome,
    _excerpt,
    _format_local_verify_failure,
    _normalize_verify_failure_fingerprint,
    _step_id,
)
from forgecruise.handoff import ClaimConflictError
from forgecruise.models import (
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    Lesson,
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
    compute_spec_sha,
    utc_now_iso,
)
from forgecruise.review import (
    build_issue_ledger,
    evaluate_convergence_progress,
    normalize_finding_fingerprint,
)
from forgecruise.workspace import WorkspaceError


class _DispatchMixin(_SelectorMixin):
    """Stage 1 Dispatch inner loop producing reviewed, verified worktree handoffs."""

    def dispatch_spec(
        self,
        spec: SpecContract,
        *,
        claimed_run: RunRecord | None = None,
        active_lessons: list[Lesson] | None = None,
        stop_event: threading.Event | None = None,
    ) -> RunRecord:
        """Execute Stage 1 inner quality loop (Code -> Review -> Verify -> Fix -> Handoff)."""
        return self._dispatch_spec_internal(
            spec,
            run_stage=RunStage.DISPATCH,
            keep_worktree_on_success=False,
            claimed_run=claimed_run,
            active_lessons=active_lessons,
            stop_event=stop_event,
        ).run

    def _dispatch_spec_internal(
        self,
        spec: SpecContract,
        *,
        run_stage: RunStage,
        keep_worktree_on_success: bool,
        claimed_run: RunRecord | None = None,
        active_lessons: list[Lesson] | None = None,
        stop_event: threading.Event | None = None,
    ) -> _DispatchOutcome:
        if spec.is_promotion:
            raise ValueError(
                f"Spec {spec.id} is a Promotion Spec and must execute on Converge, not Dispatch."
            )

        spec_sha = compute_spec_sha(spec)
        branch_name = f"fc/{spec.id}-{spec.slug}"
        executor_host = self.config.resolved_host_id()
        handoff_stage = HandoffStage.DISPATCH

        # Atomic fc/state claim BEFORE touching target repo or creating local run
        if self._handoff_enabled():
            assert self.handoff_channel is not None
            claim_env = HandoffEnvelope(
                project_id=self.project_id,
                spec_id=spec.id,
                spec_sha=spec_sha,
                owner=spec.owner,
                executor_host=executor_host,
                stage=HandoffStage.DISPATCH,
                state=HandoffState.CLAIMING,
                branch_name=branch_name,
            )
            try:
                self.handoff_channel.claim_spec(claim_env)
            except ClaimConflictError:
                if claimed_run is not None:
                    self.store.update_run(
                        claimed_run.model_copy(
                            update={
                                "phase": RunPhase.ABORTED,
                                "status_reason": (
                                    "Skipped dispatch due to concurrent fc/state claim."
                                ),
                                "finished_at": utc_now_iso(),
                            }
                        )
                    )
                raise

        original_spec_raw = self.spec_store.resolve_spec_path(spec).read_text(encoding="utf-8")
        resolved_lessons = (
            list(active_lessons) if active_lessons is not None else self._lesson_provider(spec)
        )
        lesson_ids = [lesson.id for lesson in resolved_lessons]
        max_dispatch_rounds = self.config.max_dispatch_autofix_rounds

        if claimed_run is not None:
            run = claimed_run
        else:
            run_id = self.store.next_run_id()
            self.sync_specs()

            run = RunRecord(
                id=run_id,
                spec_id=spec.id,
                phase=RunPhase.CODING,
                stage=run_stage,
                branch_name=branch_name,
                target_branch=spec.target_branch,
                max_autofix_rounds=(
                    max_dispatch_rounds
                    if run_stage == RunStage.DISPATCH
                    else self.config.max_autofix_rounds
                ),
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

        if self._handoff_enabled():
            self._publish_handoff_state(
                spec=spec,
                run=run,
                stage=HandoffStage.DISPATCH,
                state=HandoffState.RUNNING,
            )

        # Lazy integration branch provisioning & cross-branch dependency ancestor check
        all_specs = self.spec_store.list_specs(include_archived=True)
        by_id = {item.id: item for item in all_specs}
        effective_base = self._resolve_effective_base(spec, all_specs)

        provisioned_sha: str | None = None
        provision_error: str | None = None
        with self.repo_locks.git_admin():
            if not self.sandbox.branch_exists(spec.target_branch):
                if (
                    not self.config.is_protected_branch(spec.target_branch)
                    and effective_base is not None
                ):
                    try:
                        provisioned_sha = self.host.ensure_branch(
                            branch_name=spec.target_branch,
                            base_branch=effective_base,
                        )
                    except Exception as exc:
                        provision_error = (
                            f"Failed to provision integration branch {spec.target_branch!r} "
                            f"from {effective_base!r}: {exc}"
                        )
                elif self.config.is_protected_branch(spec.target_branch):
                    provision_error = (
                        f"Protected target branch {spec.target_branch!r} does not exist "
                        "and cannot be auto-provisioned."
                    )
                else:
                    provision_error = (
                        f"Target branch {spec.target_branch!r} does not exist and has no "
                        "base_branch or active Promotion Spec to provision from."
                    )

        if provision_error is not None:
            paused = self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=provision_error,
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                handoff_stage=handoff_stage,
                error_excerpt=_excerpt(provision_error),
            )
            return _DispatchOutcome(run=paused)
        if provisioned_sha is not None and effective_base is not None:
            self.store.append_event(
                "branch.provisioned",
                (
                    f"Provisioned integration branch {spec.target_branch!r} "
                    f"from {effective_base!r} ({provisioned_sha[:8]})."
                ),
                spec_id=spec.id,
                run_id=run.id,
                payload={
                    "branch": spec.target_branch,
                    "base_branch": effective_base,
                    "sha": provisioned_sha,
                },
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
                        paused = self._pause_needs_human(
                            spec=spec,
                            run=run,
                            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                            reason=reason,
                            suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                            handoff_stage=handoff_stage,
                            error_excerpt=reason,
                        )
                        return _DispatchOutcome(run=paused)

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
                handoff_stage=handoff_stage,
                error_excerpt=_excerpt(str(exc)),
            )
            return _DispatchOutcome(run=paused)

        wt_meta = self._safe_get_worktree_metadata(worktree_path)
        run = self.store.update_run(
            run.model_copy(
                update={
                    "worktree_path": str(worktree_path),
                    "base_sha": base_sha,
                    "ade_provider": wt_meta.get("ade_provider") or run.ade_provider,
                    "ade_workspace_ref": wt_meta.get("ade_workspace_ref") or run.ade_workspace_ref,
                    "coding_session_ref": wt_meta.get("ade_session_ref") or run.coding_session_ref,
                }
            )
        )
        self._safe_report_worktree_status(
            worktree_path,
            status="in_progress",
            comment=f"Dispatch coding started for {spec.id}.",
        )

        # Initial coding pass (round 0) with progress-aware bounded continuation
        run, coding_ok = self._run_coding_with_continuation(
            spec=spec,
            run=run,
            worktree_path=worktree_path,
            base_sha=base_sha,
            round_num=0,
            is_autofix=False,
            active_lessons=resolved_lessons,
            prior_findings=[],
            verify_failure_output="",
            original_spec_raw=original_spec_raw,
            runner=self.runner,
            session_ref=run.coding_session_ref,
            handoff_stage=handoff_stage,
            stop_event=stop_event,
        )
        if not coding_ok:
            return _DispatchOutcome(run=run)

        # Bounded inner quality loop: Path Check -> Local Commit -> 0-Lessons Review -> Local Verify
        round_num = 0
        prev_head_sha: str | None = None
        frozen_ledger: list[ReviewFinding] = []
        round_blocking_counts: list[int] = []
        round_fingerprints: list[set[str]] = []
        last_verify_failure_fingerprint: str | None = None
        dispatch_verify_cmd = self._resolve_verify_cmd(spec, stage="dispatch")
        last_diff_text = ""

        while True:
            self._enforce_spec_immutability(spec, original_spec_raw)

            # 1. Control-plane path boundary check BEFORE committing anything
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
                self._persist_run_evidence(
                    spec,
                    run,
                    diff_stats=self._collect_diff_stats(worktree_path, base_sha, spec),
                )
                paused = self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                    reason=boundary.reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=boundary.reason,
                )
                return _DispatchOutcome(run=paused)

            # 2. Local worktree commit only (no PR opened or pushed until inner quality loop passes)
            commit_msg = (
                f"{spec.kind.value}: {spec.title} ({spec.id})"
                if round_num == 0
                else f"fix: address dispatch review and verification feedback (round {round_num})"
            )
            head_sha = self.sandbox.commit_all(worktree_path, commit_msg)
            last_diff_text = self.sandbox.get_diff(worktree_path, base_sha)
            run = self.store.update_run(run.model_copy(update={"head_sha": head_sha}))
            self._persist_run_evidence(
                spec,
                run,
                diff_stats=self._collect_diff_stats(
                    worktree_path, base_sha, spec, diff_text=last_diff_text
                ),
            )

            # 3. Epistemically Isolated Independent Review (ZERO lessons, ZERO session_ref)
            run = self._set_run_phase(run, RunPhase.IN_REVIEW)
            self._safe_report_worktree_status(
                worktree_path,
                status="in_review",
                comment=f"Dispatch independent review round {round_num}.",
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
                review_res = self._run_convergent_review(
                    run_id=run.id,
                    spec=spec,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    round_num=round_num,
                    diff_text=last_diff_text,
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
                paused = self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=f"Independent review failed: {exc}",
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=_excerpt(str(exc)),
                )
                return _DispatchOutcome(run=paused)

            self.store.add_findings(review_res.findings)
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
                        paused = self._pause_needs_human(
                            spec=spec,
                            run=run,
                            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                            reason=convergence_reason,
                            suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                            handoff_stage=handoff_stage,
                            error_excerpt=_excerpt(
                                "\n".join(f"- [{f.severity.value}] {f.title}" for f in blocking[:5])
                                or convergence_reason
                            ),
                        )
                        return _DispatchOutcome(run=paused)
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
                        handoff_stage=handoff_stage,
                        error_excerpt=_excerpt(
                            "\n".join(f"- [{f.severity.value}] {f.title}" for f in blocking[:5])
                            or reason
                        ),
                    )
                    return _DispatchOutcome(run=paused)
                if stop_event is not None and stop_event.is_set():
                    shutdown_reason = (
                        f"Graceful shutdown requested before starting Auto-Fix round "
                        f"{round_num + 1} for {spec.id}."
                    )
                    paused = self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=shutdown_reason,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        handoff_stage=handoff_stage,
                        error_excerpt=_excerpt(
                            "\n".join(f"- [{f.severity.value}] {f.title}" for f in blocking[:5])
                            or shutdown_reason
                        ),
                    )
                    return _DispatchOutcome(run=paused)
                round_num += 1
                run, ok = self._execute_autofix_round(
                    spec=spec,
                    run=run,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    round_num=round_num,
                    active_lessons=resolved_lessons,
                    prior_findings=blocking,
                    verify_failure_output="",
                    original_spec_raw=original_spec_raw,
                    runner=self.runner,
                    session_ref=run.coding_session_ref,
                    handoff_stage=handoff_stage,
                    stop_event=stop_event,
                )
                if not ok:
                    return _DispatchOutcome(run=run)
                continue

            # 4. Deterministic Local Verification
            run = self._set_run_phase(run, RunPhase.VERIFYING)
            recheck = self.check_worktree_paths(spec, worktree_path, base_sha=base_sha)
            if not recheck.passed:
                paused = self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                    reason=recheck.reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=recheck.reason,
                )
                return _DispatchOutcome(run=paused)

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
            failure_log = _format_local_verify_failure(cmd_res) if not cmd_res.succeeded else ""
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
                        "output_excerpt": _excerpt(
                            failure_log if not cmd_res.succeeded else cmd_res.combined_output
                        ),
                        "finished_at": utc_now_iso(),
                    }
                )
            )
            run = self.store.update_run(
                run.model_copy(update={"verify_ms": run.verify_ms + cmd_res.duration_ms})
            )

            if not cmd_res.succeeded:
                verify_fingerprint = _normalize_verify_failure_fingerprint(failure_log)
                if (
                    verify_fingerprint
                    and last_verify_failure_fingerprint is not None
                    and verify_fingerprint == last_verify_failure_fingerprint
                ):
                    reason = (
                        "Verify stagnation guard tripped: identical verification/CI failure "
                        f"repeated across consecutive rounds (round {round_num}, "
                        f"fingerprint={verify_fingerprint[:12]})."
                    )
                    paused = self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=reason,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        handoff_stage=handoff_stage,
                        error_excerpt=_excerpt(failure_log),
                    )
                    return _DispatchOutcome(run=paused)
                last_verify_failure_fingerprint = verify_fingerprint or None

                if round_num >= max_dispatch_rounds:
                    reason = (
                        f"Circuit breaker tripped: verification failed after "
                        f"{round_num} autofix round(s) ({dispatch_verify_cmd})."
                    )
                    paused = self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=reason,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        handoff_stage=handoff_stage,
                        error_excerpt=_excerpt(failure_log),
                    )
                    return _DispatchOutcome(run=paused)

                if stop_event is not None and stop_event.is_set():
                    shutdown_reason = (
                        f"Graceful shutdown requested before starting verify Auto-Fix round "
                        f"{round_num + 1} for {spec.id}."
                    )
                    paused = self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=shutdown_reason,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        handoff_stage=handoff_stage,
                        error_excerpt=_excerpt(failure_log or shutdown_reason),
                    )
                    return _DispatchOutcome(run=paused)

                round_num += 1
                before_verify_autofix_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
                run, ok = self._execute_autofix_round(
                    spec=spec,
                    run=run,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    round_num=round_num,
                    active_lessons=resolved_lessons,
                    prior_findings=[],
                    verify_failure_output=failure_log,
                    original_spec_raw=original_spec_raw,
                    runner=self.runner,
                    session_ref=run.coding_session_ref,
                    handoff_stage=handoff_stage,
                    stop_event=stop_event,
                )
                if not ok:
                    return _DispatchOutcome(run=run)
                after_verify_autofix_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
                if after_verify_autofix_snapshot == before_verify_autofix_snapshot:
                    reason = (
                        f"Verify stagnation guard tripped: Auto-Fix round {round_num} made "
                        f"zero worktree changes after verification failure ({dispatch_verify_cmd})."
                    )
                    paused = self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=reason,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        handoff_stage=handoff_stage,
                        error_excerpt=_excerpt(failure_log),
                    )
                    return _DispatchOutcome(run=paused)
                continue

            # Inner loop passed cleanly!
            reviewed_head_sha = head_sha
            break

        # 5. Deterministic Handoff: path check -> commit -> push/PR -> fc/state ready_for_converge
        try:
            envelope, pr_info = self._handoff_worktree_with_pr(
                spec,
                worktree_path,
                base_sha=base_sha,
                branch_name=branch_name,
                commit_message=f"{spec.kind.value}: {spec.title} ({spec.id})",
                coding_ms=run.coding_ms + run.autofix_ms,
                local_review_ms=run.review_ms,
                dispatch_rounds=round_num,
                lessons_used=lesson_ids,
                ade_provider=run.ade_provider,
                ade_workspace_ref=run.ade_workspace_ref,
                ade_session_ref=run.coding_session_ref,
                reviewed_head_sha=reviewed_head_sha,
                review_profile=self._resolve_review_profile(stage="dispatch"),
                verify_profile=self._resolve_verify_profile(spec, stage="dispatch"),
            )
        except PathBoundaryViolationError as exc:
            paused = self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                reason=str(exc),
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                handoff_stage=handoff_stage,
                error_excerpt=_excerpt(str(exc)),
            )
            return _DispatchOutcome(run=paused)
        except Exception as exc:
            self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=round_num,
                    kind=StepKind.PR_SYNC,
                    status=StepStatus.FAILED,
                    summary=f"Handoff / PR sync failed: {exc}",
                    finished_at=utc_now_iso(),
                )
            )
            paused = self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=f"Handoff / PR sync failed: {exc}",
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                handoff_stage=handoff_stage,
                error_excerpt=_excerpt(str(exc)),
            )
            return _DispatchOutcome(run=paused)

        final_head_sha = envelope.head_sha or reviewed_head_sha

        pr_mergeable = pr_info.mergeable if pr_info is not None else True
        pr_sync_summary = (
            f"Synchronized PR #{envelope.pr_number} at {final_head_sha[:8]}"
            if envelope.pr_number is not None
            else f"Pushed branch {branch_name} at {final_head_sha[:8]} for shared Bot PR"
        )
        self.store.add_step(
            TimelineStep(
                id=_step_id(),
                run_id=run.id,
                round_num=round_num,
                kind=StepKind.PR_SYNC,
                status=StepStatus.PASSED if pr_mergeable else StepStatus.FAILED,
                summary=pr_sync_summary,
                diff_excerpt=_excerpt(last_diff_text),
                finished_at=utc_now_iso(),
            )
        )
        run = self.store.update_run(
            run.model_copy(
                update={
                    "head_sha": final_head_sha,
                    "pr_number": envelope.pr_number,
                    "pr_url": envelope.pr_url,
                    "pr_approved": pr_info.approved if pr_info is not None else False,
                }
            )
        )

        if not pr_mergeable and pr_info is not None:
            reason = f"PR #{pr_info.number} has a Git merge conflict with {spec.target_branch}."
            paused = self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=reason,
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                handoff_stage=handoff_stage,
                error_excerpt=reason,
            )
            return _DispatchOutcome(run=paused)

        if run_stage == RunStage.DISPATCH:
            run = self.store.update_run(
                run.model_copy(
                    update={
                        "status_reason": "Dispatched and handed off to Converge.",
                        "finished_at": utc_now_iso(),
                    }
                )
            )
            self._safe_report_worktree_status(
                worktree_path,
                status="in_review",
                comment="Handed off to Converge (ready_for_converge).",
            )
            self.store.append_event(
                "run.handed_off",
                f"Dispatched {spec.id} and handed off to Converge ({final_head_sha[:8]}).",
                spec_id=spec.id,
                run_id=run.id,
                payload={
                    "branch": branch_name,
                    "head_sha": final_head_sha,
                    "pr_number": envelope.pr_number,
                    "pr_url": envelope.pr_url,
                    "state": HandoffState.READY_FOR_CONVERGE.value,
                },
            )
            if not keep_worktree_on_success:
                self.sandbox.cleanup_worktree(worktree_path)

        return _DispatchOutcome(
            run=run,
            envelope=envelope,
            pr=pr_info,
            worktree_path=worktree_path if keep_worktree_on_success else None,
            base_sha=base_sha if keep_worktree_on_success else None,
            reviewed_head_sha=reviewed_head_sha,
        )
