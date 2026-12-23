"""Continuation coding, convergent review wrapper, evidence persistence, pause, and merge."""

from __future__ import annotations

import contextlib
import threading
from pathlib import Path
from typing import Any

from forgecruise.engine.base import _WorkflowEngineBase
from forgecruise.engine.types import _excerpt, _step_id
from forgecruise.harness.evidence import (
    build_evidence_brief,
    enrich_diff_stats,
    parse_unified_diff_stats,
)
from forgecruise.harness.structural_diff import compute_structural_diff
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CodingRequest,
    EvidenceBrief,
    FileDiffStat,
    FindingDisposition,
    HandoffStage,
    HandoffState,
    Lesson,
    NeedsHumanGate,
    PullRequestInfo,
    ReviewFinding,
    ReviewResult,
    RunPhase,
    RunRecord,
    SpecContract,
    StepKind,
    StepStatus,
    StructuralDiff,
    TimelineStep,
    utc_now_iso,
)
from forgecruise.ports import AgentRunner
from forgecruise.review import ReviewOrchestrator, split_unified_diff_by_file
from forgecruise.runners.base import RunnerTimeoutError
from forgecruise.workspace import WorkspaceError


class _LifecycleMixin(_WorkflowEngineBase):
    """Coding continuation, convergent review, autofix, evidence, pause, and merge helpers."""

    @staticmethod
    def _build_continuation_context(
        *,
        changed_files: list[str],
        diff_text: str,
        partial_output: str,
        timeout_sec: int,
        attempt: int,
        max_continuations: int,
    ) -> str:
        stats_by_file: dict[str, tuple[int, int]] = {}
        for rel_path, chunk in split_unified_diff_by_file(diff_text):
            added = 0
            removed = 0
            for line in chunk.splitlines():
                if line.startswith("+++") or line.startswith("---"):
                    continue
                if line.startswith("+"):
                    added += 1
                elif line.startswith("-"):
                    removed += 1
            stats_by_file[rel_path] = (added, removed)

        lines = [
            f"- Previous attempt timed out after `{timeout_sec}s` "
            f"(launching continuation `{attempt}/{max_continuations}`).",
            f"- Preserved changed files in worktree ({len(changed_files)} total):",
        ]
        max_listed = 50
        for rel_path in changed_files[:max_listed]:
            if rel_path in stats_by_file:
                added, removed = stats_by_file[rel_path]
                lines.append(f"  - `{rel_path}` (+{added}/-{removed})")
            else:
                lines.append(f"  - `{rel_path}` (new/untracked or binary)")
        if len(changed_files) > max_listed:
            lines.append(f"  - ... and {len(changed_files) - max_listed} more file(s)")

        excerpt = _excerpt(partial_output, limit=1600)
        if excerpt:
            lines.extend(
                [
                    "- Bounded partial output from timed-out turn:",
                    "```text",
                    excerpt,
                    "```",
                ]
            )
        return "\n".join(lines)

    def _run_coding_with_continuation(
        self,
        *,
        spec: SpecContract,
        run: RunRecord,
        worktree_path: Path,
        base_sha: str,
        round_num: int,
        is_autofix: bool,
        active_lessons: list[Lesson],
        prior_findings: list[ReviewFinding],
        verify_failure_output: str,
        original_spec_raw: str | None = None,
        immutability_spec: SpecContract | None = None,
        runner: AgentRunner | None = None,
        session_ref: str | None = None,
        handoff_stage: HandoffStage | None = None,
        stop_event: threading.Event | None = None,
    ) -> tuple[RunRecord, bool]:
        effective_runner = runner or self.runner
        active_session_ref = session_ref if session_ref is not None else run.coding_session_ref
        lesson_ids = [lesson.id for lesson in active_lessons]
        effective_timeout = spec.coding_timeout_sec or self.config.coding_timeout_sec
        effective_max_continuations = (
            spec.max_coding_continuations
            if spec.max_coding_continuations is not None
            else self.config.max_coding_continuations
        )
        step_kind = StepKind.AUTOFIX if is_autofix else StepKind.CODING
        stage_label = f"Auto-Fix round {round_num}" if is_autofix else "Coding runner"
        duration_field = "autofix_ms" if is_autofix else "coding_ms"

        attempt = 0
        continuation_context = ""
        total_elapsed_ms = 0

        while True:
            if attempt == 0:
                running_summary = (
                    f"Running Auto-Fix round {round_num}"
                    if is_autofix
                    else f"Running Coding Agent in isolated worktree ({run.branch_name})"
                )
            else:
                running_summary = (
                    f"Running Auto-Fix round {round_num} continuation "
                    f"{attempt}/{effective_max_continuations}"
                    if is_autofix
                    else f"Running Coding Agent continuation "
                    f"{attempt}/{effective_max_continuations} ({run.branch_name})"
                )

            attempt_step = self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=round_num,
                    kind=step_kind,
                    status=StepStatus.RUNNING,
                    summary=running_summary,
                    lessons_injected=lesson_ids,
                )
            )
            before_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)

            coding_request = CodingRequest(
                run_id=run.id,
                spec=spec,
                worktree_path=worktree_path,
                base_sha=base_sha,
                round_num=round_num,
                is_autofix=is_autofix,
                prior_findings=prior_findings,
                verify_failure_output=verify_failure_output,
                session_ref=active_session_ref,
                timeout_sec=effective_timeout,
                continuation_attempt=attempt,
                continuation_context=continuation_context,
            )
            sem_ctx = (
                self._agent_call_semaphore
                if self._agent_call_semaphore is not None
                else contextlib.nullcontext()
            )
            try:
                with sem_ctx:
                    coding_res = effective_runner.run_coding(coding_request, active_lessons)
            except RunnerTimeoutError as exc:
                total_elapsed_ms += exc.elapsed_ms
                current_ms = run.autofix_ms if is_autofix else run.coding_ms
                run = self.store.update_run(
                    run.model_copy(update={duration_field: current_ms + exc.elapsed_ms})
                )
                self.store.update_step(
                    attempt_step.model_copy(
                        update={
                            "status": StepStatus.FAILED,
                            "summary": (
                                f"{stage_label} timed out after {exc.timeout_sec}s "
                                f"(attempt {attempt + 1})"
                            ),
                            "duration_ms": exc.elapsed_ms,
                            "output_excerpt": _excerpt(exc.partial_output or str(exc)),
                            "finished_at": utc_now_iso(),
                        }
                    )
                )

                # Priority 1: Enforce spec immutability & path boundaries before continuing
                spec_mutated = (
                    self._enforce_spec_immutability(immutability_spec or spec, original_spec_raw)
                    if original_spec_raw is not None
                    else False
                )
                boundary = self.sandbox.check_path_boundaries(worktree_path, base_sha, spec)
                run = self.store.update_run(
                    run.model_copy(update={"changed_files": boundary.changed_files})
                )
                if spec_mutated or not boundary.passed:
                    reasons: list[str] = []
                    if spec_mutated:
                        reasons.append(
                            "Spec contract frontmatter was mutated during timed-out turn"
                        )
                    if not boundary.passed and boundary.reason:
                        reasons.append(boundary.reason)
                    violation_reason = "; ".join(reasons) or "Path boundary violation"
                    self.store.add_step(
                        TimelineStep(
                            id=_step_id(),
                            run_id=run.id,
                            round_num=round_num,
                            kind=StepKind.PATH_CHECK,
                            status=StepStatus.FAILED,
                            summary=violation_reason,
                            finished_at=utc_now_iso(),
                        )
                    )
                    paused = self._pause_needs_human(
                        spec=immutability_spec or spec,
                        run=run,
                        gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                        reason=violation_reason,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        handoff_stage=handoff_stage,
                        error_excerpt=violation_reason,
                    )
                    return paused, False

                # Priority 2: Deterministic progress detection via worktree state snapshot
                after_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
                if after_snapshot == before_snapshot:
                    stalled_reason = (
                        f"{stage_label} stalled and timed out after {exc.timeout_sec}s "
                        f"with zero worktree progress (attempt {attempt + 1})."
                    )
                    paused = self._pause_needs_human(
                        spec=immutability_spec or spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=stalled_reason,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        handoff_stage=handoff_stage,
                        error_excerpt=_excerpt(exc.partial_output or stalled_reason),
                    )
                    return paused, False

                # Priority 3: Bounded continuation when real progress occurred and budget remains
                if attempt < effective_max_continuations:
                    if stop_event is not None and stop_event.is_set():
                        shutdown_reason = (
                            f"{stage_label} interrupted by graceful shutdown before "
                            f"continuation {attempt + 1}/{effective_max_continuations}."
                        )
                        paused = self._pause_needs_human(
                            spec=immutability_spec or spec,
                            run=run,
                            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                            reason=shutdown_reason,
                            suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                            handoff_stage=handoff_stage,
                            error_excerpt=_excerpt(exc.partial_output or shutdown_reason),
                        )
                        return paused, False
                    next_attempt = attempt + 1
                    diff_text = self.sandbox.get_diff(worktree_path, base_sha)
                    continuation_context = self._build_continuation_context(
                        changed_files=boundary.changed_files,
                        diff_text=diff_text,
                        partial_output=exc.partial_output,
                        timeout_sec=exc.timeout_sec,
                        attempt=next_attempt,
                        max_continuations=effective_max_continuations,
                    )
                    self.store.append_event(
                        "run.coding_continuation",
                        (
                            f"{stage_label} timed out after {exc.timeout_sec}s with progress "
                            f"({len(boundary.changed_files)} changed file(s)); launching "
                            f"continuation {next_attempt}/{effective_max_continuations}."
                        ),
                        spec_id=spec.id,
                        run_id=run.id,
                        payload={
                            "continuation_attempt": next_attempt,
                            "max_continuations": effective_max_continuations,
                            "timeout_sec": exc.timeout_sec,
                            "changed_files_count": len(boundary.changed_files),
                        },
                    )
                    attempt = next_attempt
                    continue

                # Continuation budget exhausted (including max_coding_continuations == 0)
                attempts_total = attempt + 1
                elapsed_sec = round(total_elapsed_ms / 1000.0, 1)
                exhausted_reason = (
                    f"{stage_label} timed out and exhausted continuation budget after "
                    f"{attempts_total} attempt(s) ({effective_max_continuations} continuation(s) "
                    f"max, {elapsed_sec}s elapsed; {len(boundary.changed_files)} changed file(s) "
                    "preserved in worktree)."
                )
                paused = self._pause_needs_human(
                    spec=immutability_spec or spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=exhausted_reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=_excerpt(exc.partial_output or exhausted_reason),
                )
                return paused, False

            except Exception as exc:
                self.store.update_step(
                    attempt_step.model_copy(
                        update={
                            "status": StepStatus.FAILED,
                            "summary": f"{stage_label} failed: {exc}",
                            "finished_at": utc_now_iso(),
                        }
                    )
                )
                paused = self._pause_needs_human(
                    spec=immutability_spec or spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=f"{stage_label} failed: {exc}",
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=_excerpt(str(exc)),
                )
                return paused, False

            self.store.update_step(
                attempt_step.model_copy(
                    update={
                        "status": StepStatus.PASSED,
                        "summary": coding_res.summary,
                        "duration_ms": coding_res.duration_ms,
                        "output_excerpt": _excerpt(coding_res.output_log),
                        "finished_at": utc_now_iso(),
                    }
                )
            )
            current_ms = run.autofix_ms if is_autofix else run.coding_ms
            run_updates: dict[str, Any] = {duration_field: current_ms + coding_res.duration_ms}
            if coding_res.session_ref:
                active_session_ref = coding_res.session_ref
                run_updates["coding_session_ref"] = coding_res.session_ref
            run = self.store.update_run(run.model_copy(update=run_updates))
            return run, True

    def _get_review_orchestrator(self, runner: AgentRunner | None = None) -> ReviewOrchestrator:
        if runner is None or runner is self.review_orchestrator.runner:
            return self.review_orchestrator
        return ReviewOrchestrator(
            sandbox=self.sandbox,
            runner=runner,
            skeptic_verifier_runner=self.skeptic_verifier_runner,
            policy=self.config.review_policy,
            review_timeout_sec=self.config.review_timeout_sec,
            agent_call_semaphore=self._agent_call_semaphore,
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
        policy: Any | None = None,
    ) -> ReviewResult:
        """Delegate a 0-Lessons review round to `ReviewOrchestrator`."""
        orchestrator = self._get_review_orchestrator(runner)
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
            policy=policy,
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
        poc_evaluated = [
            item
            for item in result.findings
            if item.poc_status in {"confirmed", "refuted", "inconclusive"}
        ]
        if result.poc_proposals or poc_evaluated:
            poc_confirmed = sum(1 for item in result.findings if item.poc_status == "confirmed")
            poc_refuted = sum(1 for item in result.findings if item.poc_status == "refuted")
            poc_inconclusive = sum(
                1 for item in result.findings if item.poc_status == "inconclusive"
            )
            poc_skipped = sum(1 for item in result.findings if item.poc_status == "skipped")
            self.store.append_event(
                "review.poc_verified",
                (
                    f"PoC verification gate audited round {round_num} findings for {spec.id}: "
                    f"{poc_confirmed} confirmed, {poc_refuted} refuted, "
                    f"{poc_inconclusive} inconclusive."
                ),
                spec_id=spec.id,
                run_id=run_id,
                payload={
                    "round": round_num,
                    "confirmed": poc_confirmed,
                    "refuted": poc_refuted,
                    "inconclusive": poc_inconclusive,
                    "skipped": poc_skipped,
                    "proposals_total": len(result.poc_proposals),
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
        original_spec_raw: str | None = None,
        immutability_spec: SpecContract | None = None,
        runner: AgentRunner | None = None,
        session_ref: str | None = None,
        handoff_stage: HandoffStage | None = None,
        stop_event: threading.Event | None = None,
    ) -> tuple[RunRecord, bool]:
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

        return self._run_coding_with_continuation(
            spec=spec,
            run=run,
            worktree_path=worktree_path,
            base_sha=base_sha,
            round_num=round_num,
            is_autofix=True,
            active_lessons=active_lessons,
            prior_findings=prior_findings,
            verify_failure_output=verify_failure_output,
            original_spec_raw=original_spec_raw,
            immutability_spec=immutability_spec,
            runner=runner,
            session_ref=session_ref,
            handoff_stage=handoff_stage,
            stop_event=stop_event,
        )

    def _collect_diff_stats(
        self,
        worktree_path: Path | None,
        base_sha: str | None,
        spec: SpecContract,
        *,
        diff_text: str = "",
    ) -> list[FileDiffStat]:
        raw_stats: list[FileDiffStat] = []
        if worktree_path is not None and base_sha and worktree_path.exists():
            numstat_fn = getattr(self.sandbox, "get_diff_numstat", None)
            if callable(numstat_fn):
                with contextlib.suppress(Exception):
                    candidate = numstat_fn(worktree_path, base_sha)
                    if isinstance(candidate, list):
                        raw_stats = [item for item in candidate if isinstance(item, FileDiffStat)]
        if not raw_stats and diff_text:
            raw_stats = parse_unified_diff_stats(diff_text)
        return enrich_diff_stats(
            raw_stats,
            protected_paths=self.config.protected_paths,
            allowed_paths=spec.allowed_paths,
            authorized_protected_paths=spec.authorized_protected_paths,
        )

    def _collect_structural_diff(
        self,
        run: RunRecord,
        *,
        worktree_path: Path | None = None,
        changed_files: list[str] | None = None,
    ) -> StructuralDiff | None:
        files = list(changed_files if changed_files is not None else run.changed_files)
        if not files:
            return None
        candidate_root: Path | None = None
        if worktree_path is not None and worktree_path.is_dir():
            candidate_root = worktree_path
        elif run.worktree_path and Path(run.worktree_path).is_dir():
            candidate_root = Path(run.worktree_path)
        elif self.repo_root.is_dir():
            candidate_root = self.repo_root
        if candidate_root is None:
            return None
        with contextlib.suppress(Exception):
            return compute_structural_diff(
                candidate_root,
                base_sha=run.base_sha,
                head_sha=run.head_sha,
                changed_files=files,
            )
        return None

    def _persist_run_evidence(
        self,
        spec: SpecContract,
        run: RunRecord,
        *,
        diff_stats: list[FileDiffStat] | None = None,
        structural_diff: StructuralDiff | None = None,
        worktree_path: Path | None = None,
    ) -> EvidenceBrief:
        existing = (
            self.store.get_run_detail(run.id)
            if (diff_stats is None or structural_diff is None)
            else None
        )
        resolved_stats = diff_stats
        if resolved_stats is None:
            resolved_stats = list(existing.diff_stats) if existing is not None else []
        changed_for_struct = (
            [s.path for s in resolved_stats] if resolved_stats else list(run.changed_files)
        )
        resolved_structural = structural_diff
        if resolved_structural is None and changed_for_struct:
            resolved_structural = self._collect_structural_diff(
                run,
                worktree_path=worktree_path,
                changed_files=changed_for_struct,
            )
        if resolved_structural is None and existing is not None:
            resolved_structural = existing.structural_diff
        steps = self.store.list_steps(run.id)
        findings = self.store.list_findings(run.id)
        brief = build_evidence_brief(
            spec=spec,
            run=run,
            steps=steps,
            findings=findings,
            diff_stats=resolved_stats,
            protected_paths=self.config.protected_paths,
            structural_diff=resolved_structural,
        )
        self.store.save_run_evidence(
            run.id,
            diff_stats=resolved_stats if diff_stats is not None else None,
            evidence_brief=brief,
            structural_diff=resolved_structural,
        )
        return brief

    def _pause_needs_human(
        self,
        *,
        spec: SpecContract,
        run: RunRecord,
        gate: NeedsHumanGate,
        reason: str,
        suggested_cli: str,
        handoff_stage: HandoffStage | None = None,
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
        self._persist_run_evidence(spec, paused)
        self._safe_report_worktree_status(
            paused.worktree_path,
            status="needs_human",
            comment=reason,
            needs_attention=True,
        )
        if handoff_stage is not None and self._handoff_enabled():
            self._publish_handoff_state(
                spec=spec,
                run=paused,
                stage=handoff_stage,
                state=HandoffState.NEEDS_HUMAN,
                gate=gate,
                reason=reason,
                error_excerpt=error_excerpt or reason,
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
            self._safe_report_worktree_status(
                run.worktree_path,
                status="completed",
                comment=f"PR #{pr.number} merged into {spec.target_branch}.",
            )
            self.sandbox.cleanup_worktree(Path(run.worktree_path))
        self.spec_store.archive_spec(spec.id)
        self._finalize_archived_spec(spec.id)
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
        self._persist_run_evidence(spec, finished)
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
        with self.repo_locks.merge_branch(spec.target_branch):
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
                        f"Merging ({merge_strategy.value}) PR #{pr.number} into "
                        f"{spec.target_branch}"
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
                    handoff_stage=HandoffStage.CONVERGE,
                    error_excerpt=_excerpt(str(exc)),
                )

            if isinstance(self.host, LocalGitAdapter) and self._handoff_enabled():
                with contextlib.suppress(WorkspaceError):
                    self._push_target_branch_to_origin(
                        self.repo_root, spec.target_branch, force=False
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
                self._safe_report_worktree_status(
                    run.worktree_path,
                    status="completed",
                    comment=merged_summary,
                )
                self.sandbox.cleanup_worktree(Path(run.worktree_path))

            self.spec_store.archive_spec(spec.id)
            self._finalize_archived_spec(spec.id)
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
            self._persist_run_evidence(spec, finished)
            self.sync_specs()
            self.store.append_event(
                "run.merged",
                f"Merged {spec.id} into {spec.target_branch} ({merge_sha[:8]}).",
                spec_id=spec.id,
                run_id=run.id,
                payload={"merge_sha": merge_sha, "pr_number": pr.number},
            )
            return finished
