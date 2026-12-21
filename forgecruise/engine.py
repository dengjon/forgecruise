"""Autonomous workflow state machine, dependency gating, bounded autofix, and crash recovery."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from forgecruise.config import ProjectConfig
from forgecruise.models import (
    CheckStatus,
    CodingRequest,
    Lesson,
    NeedsHumanGate,
    PullRequestInfo,
    PullRequestState,
    ReviewFinding,
    ReviewRequest,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecStatus,
    StepKind,
    StepStatus,
    TimelineStep,
    utc_now_iso,
)
from forgecruise.ports import AgentRunner, GitHostAdapter, WorkspaceSandbox
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import WorkspaceError

LessonProvider = Callable[[SpecContract], list[Lesson]]


def _step_id() -> str:
    return f"step-{uuid4().hex[:10]}"


def _excerpt(text: str, *, limit: int = 2400) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[:limit]}\n... [truncated]"


class WorkflowEngine:
    """Single-writer orchestrator driving Specs from `ready` through verified merge."""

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
    ) -> None:
        self.repo_root = repo_root
        self.config = config
        self.spec_store = spec_store
        self.store = store
        self.sandbox = sandbox
        self.runner = runner
        self.host = host
        self._lesson_provider: LessonProvider = lesson_provider or (lambda _spec: [])
        self._cli_flag = cli_project_flag

    def sync_specs(self) -> list[SpecContract]:
        """Synchronize filesystem Spec contracts into SQLite `specs_index`."""
        specs = self.spec_store.list_specs(include_archived=True)
        self.store.sync_specs(specs)
        return specs

    # ------------------------------------------------------------------
    # Startup Crash Recovery
    # ------------------------------------------------------------------

    def reconcile_interrupted_runs(self) -> list[RunRecord]:
        """Reconcile transient in-flight runs left behind by an interrupted process."""
        self.sync_specs()
        transient_phases = [phase for phase in RunPhase if phase.is_transient]
        interrupted = self.store.list_runs(phases=transient_phases)
        recovered: list[RunRecord] = []

        for run in interrupted:
            pr: PullRequestInfo | None = None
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
                self.spec_store.archive_spec(run.spec_id)
                self.store.append_event(
                    "run.recovered",
                    f"Recovered merged run {run.id} for {run.spec_id}.",
                    spec_id=run.spec_id,
                    run_id=run.id,
                    payload={"outcome": "merged"},
                )
                recovered.append(updated)
            elif run.pr_number is None and run.phase == RunPhase.CODING:
                # Interrupted before opening a PR: abort stale run and reset Spec to ready
                updated = self.store.update_run(
                    run.model_copy(
                        update={
                            "phase": RunPhase.ABORTED,
                            "status_reason": "Interrupted during initial coding; reset to ready.",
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
                existing_spec = self.spec_store.get_spec(run.spec_id)
                if existing_spec.status in {SpecStatus.ACTIVE, SpecStatus.NEEDS_HUMAN}:
                    self.spec_store.set_status(run.spec_id, SpecStatus.READY)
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
    # Orchestration Tick & Dispatch
    # ------------------------------------------------------------------

    def tick(self, *, spec_id: str | None = None) -> list[RunRecord]:
        """Run one orchestration cycle: resume approved PRs and dispatch ready Specs."""
        specs = self.sync_specs()
        by_id = {spec.id: spec for spec in specs}
        processed: list[RunRecord] = []

        # 1. Check Specs waiting on protected-branch human PR approval
        for spec in specs:
            if spec_id and spec.id != spec_id.strip().upper():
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
                specs = self.sync_specs()
                by_id = {item.id: item for item in specs}
            elif pr.approved and pr.checks_status == CheckStatus.PASSED and pr.mergeable:
                merged_run = self._complete_merge(spec, latest, pr)
                processed.append(merged_run)
                specs = self.sync_specs()
                by_id = {item.id: item for item in specs}

        # 2. Dispatch ready Specs whose dependencies are all merged
        active_count = len(
            self.store.list_runs(phases=[phase for phase in RunPhase if phase.is_transient])
        )
        available_slots = max(0, self.config.max_concurrent_runs - active_count)

        for spec in specs:
            if available_slots <= 0 and spec_id is None:
                break
            if spec_id and spec.id != spec_id.strip().upper():
                continue
            if spec.archived or spec.status != SpecStatus.READY:
                continue

            # Skip Specs whose latest runtime state is already active or paused on human gate
            latest = self.store.get_latest_run_for_spec(spec.id)
            if latest is not None and (
                latest.phase.is_transient or latest.phase == RunPhase.NEEDS_HUMAN
            ):
                continue

            # Defense-in-depth Gate #1 check before spending agent tokens
            if spec.spec_review and not spec.spec_approved:
                self.spec_store.set_status(spec.id, SpecStatus.REVIEW_REQUIRED)
                self.sync_specs()
                self.store.append_event(
                    "spec.review_required",
                    f"Spec {spec.id} requires human spec approval before execution.",
                    spec_id=spec.id,
                )
                continue

            deps_merged = all(
                dep_id in by_id and by_id[dep_id].status == SpecStatus.MERGED
                for dep_id in spec.depends_on
            )
            if not deps_merged:
                continue

            finished_run = self.execute_spec(spec)
            processed.append(finished_run)
            available_slots = max(0, available_slots - 1)
            specs = self.sync_specs()
            by_id = {item.id: item for item in specs}

        return processed

    # ------------------------------------------------------------------
    # Single-Spec Execution State Machine
    # ------------------------------------------------------------------

    def execute_spec(self, spec: SpecContract) -> RunRecord:
        """Execute Coding -> Review -> Bounded Auto-Fix -> Verify -> Merge for `spec`."""
        original_spec_raw = self.spec_store.resolve_spec_path(spec).read_text(encoding="utf-8")
        branch_name = f"fc/{spec.id}-{spec.slug}"
        run_id = self.store.next_run_id()
        active_lessons = self._lesson_provider(spec)
        lesson_ids = [lesson.id for lesson in active_lessons]

        self.sync_specs()

        run = RunRecord(
            id=run_id,
            spec_id=spec.id,
            phase=RunPhase.CODING,
            branch_name=branch_name,
            target_branch=spec.target_branch,
            max_autofix_rounds=self.config.max_autofix_rounds,
            lessons_used=lesson_ids,
        )
        self.store.create_run(run)
        self.store.append_event(
            "run.started",
            f"Started autonomous run {run.id} for {spec.id}.",
            spec_id=spec.id,
            run_id=run.id,
            payload={"branch": branch_name, "lessons": lesson_ids},
        )

        try:
            worktree_path, base_sha = self.sandbox.prepare_worktree(
                spec.id, branch_name, spec.target_branch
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
                    "base_sha": base_sha,
                }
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
            return self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=f"Coding runner failed: {exc}",
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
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
            run.model_copy(update={"coding_ms": run.coding_ms + coding_res.duration_ms})
        )

        # Bounded Review -> Auto-Fix -> Verify convergence loop
        round_num = 0
        while True:
            # Invariant check: ensure active Spec contract frontmatter was not mutated mid-run
            self._enforce_spec_immutability(spec, original_spec_raw)

            # 1. Control-plane path boundary check BEFORE committing or opening PR
            boundary = self.sandbox.check_path_boundaries(worktree_path, base_sha, spec)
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
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                    reason=boundary.reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                )

            # 2. Commit & synchronize Pull Request
            commit_msg = (
                f"{spec.kind.value}: {spec.title} ({spec.id})"
                if round_num == 0
                else f"fix: address review and verification feedback (round {round_num})"
            )
            head_sha = self.sandbox.commit_all(worktree_path, commit_msg)
            diff_text = self.sandbox.get_diff(worktree_path, base_sha)
            pr_body = (
                f"Autonomous Pull Request for **{spec.id}** (`{spec.kind.value}`).\n\n"
                f"Target branch: `{spec.target_branch}`"
            )
            pr = self.host.ensure_pull_request(
                spec=spec,
                branch_name=branch_name,
                target_branch=spec.target_branch,
                head_sha=head_sha,
                body=pr_body,
            )
            self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=round_num,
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
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=f"PR #{pr.number} has a Git merge conflict with {spec.target_branch}.",
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                )

            # 3. Epistemically Isolated Independent Code Review (ZERO lessons injected)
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
                review_res = self.runner.run_review(
                    ReviewRequest(
                        run_id=run.id,
                        spec=spec,
                        worktree_path=worktree_path,
                        base_sha=base_sha,
                        head_sha=head_sha,
                        round_num=round_num,
                        diff_text=diff_text,
                        changed_files=boundary.changed_files,
                    )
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
                )

            self.store.add_findings(review_res.findings)
            self.host.post_comment(
                pr_number=pr.number,
                body=f"[Round {round_num} Independent Review] {review_res.summary}",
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
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=(
                            f"Circuit breaker tripped after {round_num} autofix round(s); "
                            f"unresolved review findings: {titles}"
                        ),
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    )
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
                )
                if not ok:
                    return run
                continue

            # 4. Deterministic Control-Plane Verification
            run = self._set_run_phase(run, RunPhase.VERIFYING)
            recheck = self.sandbox.check_path_boundaries(worktree_path, base_sha, spec)
            if not recheck.passed:
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                    reason=recheck.reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                )

            verify_cmd = spec.verify_cmd or self.config.default_verify_cmd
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
            cmd_res = self.sandbox.run_verify(worktree_path, verify_cmd)
            refreshed_pr = (
                self.host.get_pull_request(branch_name=branch_name, pr_number=pr.number) or pr
            )
            verify_ok = (
                cmd_res.succeeded
                and refreshed_pr.checks_status != CheckStatus.FAILED
                and refreshed_pr.mergeable
            )
            checks_val = refreshed_pr.checks_status.value
            verify_summary = (
                f"Verification passed ({verify_cmd}) and host checks {checks_val}"
                if verify_ok
                else f"Verification failed (exit={cmd_res.exit_code}, checks={checks_val})"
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
                )

            if not verify_ok:
                failure_log = cmd_res.combined_output or refreshed_pr.checks_summary
                if round_num >= self.config.max_autofix_rounds:
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=(
                            f"Circuit breaker tripped: verification failed after "
                            f"{round_num} autofix round(s) ({verify_cmd})."
                        ),
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    )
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
                )
                if not ok:
                    return run
                continue

            # All checks & independent review green -> check protected branch approval gate
            if self.config.is_protected_branch(spec.target_branch) and not refreshed_pr.approved:
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
                    reason=(
                        f"All checks and AI review passed; awaiting human PR approval on "
                        f"protected branch {spec.target_branch!r} (PR #{refreshed_pr.number})."
                    ),
                    suggested_cli=f"forgecruise pr approve {spec.id}{self._cli_flag}",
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
            and pr.approved
            and pr.checks_status == CheckStatus.PASSED
            and pr.mergeable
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
    ) -> tuple[RunRecord, bool]:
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
            fix_res = self.runner.run_coding(
                CodingRequest(
                    run_id=run.id,
                    spec=spec,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    round_num=round_num,
                    is_autofix=True,
                    prior_findings=prior_findings,
                    verify_failure_output=verify_failure_output,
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
            run.model_copy(update={"autofix_ms": run.autofix_ms + fix_res.duration_ms})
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
            self.sandbox.cleanup_worktree(Path(run.worktree_path))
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
        merge_step = self.store.add_step(
            TimelineStep(
                id=_step_id(),
                run_id=run.id,
                round_num=run.autofix_round,
                kind=StepKind.MERGE,
                status=StepStatus.RUNNING,
                summary=f"Squash-merging PR #{pr.number} into {spec.target_branch}",
            )
        )
        commit_title = f"{spec.kind.value}: {spec.title} ({spec.id})"
        try:
            merge_sha = self.host.merge_pull_request(
                pr_number=pr.number,
                target_branch=spec.target_branch,
                commit_title=commit_title,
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
                reason=f"Failed to squash-merge PR #{pr.number}: {exc}",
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
            self.sandbox.cleanup_worktree(Path(run.worktree_path))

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
        self.store.append_event(
            "run.merged",
            f"Merged {spec.id} into {spec.target_branch} ({merge_sha[:8]}).",
            spec_id=spec.id,
            run_id=run.id,
            payload={"merge_sha": merge_sha, "pr_number": pr.number},
        )
        return finished
