"""Autonomous workflow state machine, dependency gating, bounded autofix, and crash recovery."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from forgecruise.config import ProjectConfig
from forgecruise.models import (
    BaseSyncStrategy,
    CheckStatus,
    CodingRequest,
    CommandExecutionResult,
    FindingDisposition,
    Lesson,
    MergeStrategy,
    NeedsHumanGate,
    PullRequestInfo,
    PullRequestState,
    ReviewFinding,
    ReviewResult,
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
from forgecruise.review import (
    ReviewOrchestrator,
    build_issue_ledger,
    evaluate_convergence_progress,
    normalize_finding_fingerprint,
    split_unified_diff_by_file,
)
from forgecruise.runners.codex import RunnerTimeoutError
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


_VERIFY_ISO_TS_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
)
_VERIFY_TIME_RE = re.compile(r"\b\d{2}:\d{2}:\d{2}(?:\.\d+)?\b")
_VERIFY_HEAD_SHA_RE = re.compile(r"\bhead=[0-9a-fA-F]{7,40}\b")
_VERIFY_ACTIONS_URL_RE = re.compile(r"actions/runs/\d+(?:/job/\d+)?", re.IGNORECASE)
_VERIFY_ACTIONS_RUN_HEADER_RE = re.compile(r"github actions run \d+", re.IGNORECASE)
_VERIFY_TMP_PATH_RE = re.compile(r"(?:/private)?/(?:tmp|var/folders)/[^\s:'\"<>|]+")
_VERIFY_PYTEST_TMP_RE = re.compile(r"pytest-of-[^\s/]+/pytest-\d+")
_VERIFY_HEX_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{6,}")
_VERIFY_DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|secs|seconds|min)\b")


def _format_verify_failure(
    cmd_res: CommandExecutionResult,
    refreshed_pr: PullRequestInfo,
    *,
    remote_ci_log: str = "",
) -> str:
    """Assemble local verify_cmd and remote CI failure diagnostics without short-circuiting."""
    sections: list[str] = []
    if not cmd_res.succeeded:
        local_header = f"[Local verify_cmd failed (exit={cmd_res.exit_code})]"
        local_body = cmd_res.combined_output.strip()
        sections.append(f"{local_header}\n{local_body}" if local_body else local_header)

    if refreshed_pr.checks_status == CheckStatus.FAILED:
        head_label = refreshed_pr.head_sha.strip() or "unknown"
        remote_lines = [f"[Remote CI checks failed (PR #{refreshed_pr.number}, head={head_label})]"]
        summary = refreshed_pr.checks_summary.strip()
        if summary:
            remote_lines.append(summary)
        log_text = remote_ci_log.strip()
        if log_text:
            remote_lines.append(log_text)
        sections.append("\n".join(remote_lines))

    if not sections:
        return cmd_res.combined_output.strip() or refreshed_pr.checks_summary.strip()
    return "\n\n".join(sections)


def _normalize_verify_failure_fingerprint(failure_output: str) -> str:
    """Return a deterministic SHA-256 fingerprint stripping volatile timestamps/durations/paths."""
    text = failure_output.strip()
    if not text:
        return ""
    text = _VERIFY_ISO_TS_RE.sub("<ts>", text)
    text = _VERIFY_TIME_RE.sub("<time>", text)
    text = _VERIFY_HEAD_SHA_RE.sub("head=<sha>", text)
    text = _VERIFY_ACTIONS_URL_RE.sub("actions/runs/<id>", text)
    text = _VERIFY_ACTIONS_RUN_HEADER_RE.sub("github actions run <id>", text)
    text = _VERIFY_TMP_PATH_RE.sub("<tmp>", text)
    text = _VERIFY_PYTEST_TMP_RE.sub("<pytest-tmp>", text)
    text = _VERIFY_HEX_ADDR_RE.sub("<addr>", text)
    text = _VERIFY_DURATION_RE.sub("<dur>", text)
    normalized = re.sub(r"\s+", " ", text).strip().lower()
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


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
        review_orchestrator: ReviewOrchestrator | None = None,
        skeptic_verifier_runner: AgentRunner | None = None,
    ) -> None:
        self.repo_root = repo_root
        self.config = config
        self.spec_store = spec_store
        self.store = store
        self.sandbox = sandbox
        self.runner = runner
        self.host = host
        self.skeptic_verifier_runner = skeptic_verifier_runner
        self._lesson_provider: LessonProvider = lesson_provider or (lambda _spec: [])
        self._cli_flag = cli_project_flag
        self.review_orchestrator = review_orchestrator or ReviewOrchestrator(
            sandbox=sandbox,
            runner=runner,
            skeptic_verifier_runner=skeptic_verifier_runner,
            policy=config.review_policy,
            review_timeout_sec=config.review_timeout_sec,
        )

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
            elif self._is_pr_ready_to_merge(spec.target_branch, pr):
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

            if spec.is_promotion:
                if not self._is_promotion_drained(spec, specs):
                    continue
                finished_run = self.execute_promotion(spec)
            else:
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
        if spec.is_promotion:
            return self.execute_promotion(spec)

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
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=(
                            f"Failed to provision integration branch {spec.target_branch!r} "
                            f"from {effective_base!r}: {exc}"
                        ),
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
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
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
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
                        return self._pause_needs_human(
                            spec=spec,
                            run=run,
                            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                            reason=(
                                f"Integration branch {spec.target_branch!r} does not contain "
                                f"merged dependency {dep_id} ({dep_sha[:8]}) from "
                                f"{parent_branch!r}; sync {parent_branch!r} into "
                                f"{spec.target_branch!r} before retrying."
                            ),
                            suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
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

        # Initial coding pass (round 0) with progress-aware bounded continuation
        run, coding_ok = self._run_coding_with_continuation(
            spec=spec,
            run=run,
            worktree_path=worktree_path,
            base_sha=base_sha,
            round_num=0,
            is_autofix=False,
            active_lessons=active_lessons,
            prior_findings=[],
            verify_failure_output="",
            original_spec_raw=original_spec_raw,
        )
        if not coding_ok:
            return run

        # Bounded Review -> Auto-Fix -> Verify convergence loop
        round_num = 0
        prev_head_sha: str | None = None
        frozen_ledger: list[ReviewFinding] = []
        round_blocking_counts: list[int] = []
        round_fingerprints: list[set[str]] = []
        last_verify_failure_fingerprint: str | None = None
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
                        return self._pause_needs_human(
                            spec=spec,
                            run=run,
                            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                            reason=convergence_reason,
                            suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                        )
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
                    original_spec_raw=original_spec_raw,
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
                verify_fingerprint = _normalize_verify_failure_fingerprint(failure_log)
                if (
                    verify_fingerprint
                    and last_verify_failure_fingerprint is not None
                    and verify_fingerprint == last_verify_failure_fingerprint
                ):
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=(
                            "Verify stagnation guard tripped: identical verification/CI failure "
                            f"repeated across consecutive rounds (round {round_num}, "
                            f"fingerprint={verify_fingerprint[:12]})."
                        ),
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    )
                last_verify_failure_fingerprint = verify_fingerprint or None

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
                before_verify_autofix_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
                run, ok = self._execute_autofix_round(
                    spec=spec,
                    run=run,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    round_num=round_num,
                    active_lessons=active_lessons,
                    prior_findings=[],
                    verify_failure_output=failure_log,
                    original_spec_raw=original_spec_raw,
                )
                if not ok:
                    return run
                after_verify_autofix_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
                if after_verify_autofix_snapshot == before_verify_autofix_snapshot:
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=(
                            f"Verify stagnation guard tripped: Auto-Fix round {round_num} made "
                            f"zero worktree changes after verification failure ({verify_cmd})."
                        ),
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    )
                continue

            # All checks & independent review green -> check protected / CI checks gate
            if not self._is_pr_ready_to_merge(spec.target_branch, refreshed_pr):
                if self.config.is_protected_branch(spec.target_branch):
                    reason = (
                        f"All checks and AI review passed; awaiting human PR approval on "
                        f"protected branch {spec.target_branch!r} (PR #{refreshed_pr.number})."
                    )
                    suggested_cli = f"forgecruise pr approve {spec.id}{self._cli_flag}"
                else:
                    reason = (
                        f"Waiting for CI checks to pass on {spec.target_branch!r} "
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
            branch_name=source_branch,
            target_branch=target_branch,
            max_autofix_rounds=max_rounds,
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

            verify_cmd = spec.verify_cmd or self.config.default_verify_cmd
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
                verify_fingerprint = _normalize_verify_failure_fingerprint(failure_log)
                if (
                    verify_fingerprint
                    and last_verify_failure_fingerprint is not None
                    and verify_fingerprint == last_verify_failure_fingerprint
                ):
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=(
                            "Promotion verify stagnation guard tripped: identical "
                            f"verification/CI failure repeated across consecutive rounds "
                            f"(round {round_num}, fingerprint={verify_fingerprint[:12]})."
                        ),
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    )
                last_verify_failure_fingerprint = verify_fingerprint or None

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
                )
                if not ok:
                    return run
                after_verify_autofix_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
                if after_verify_autofix_snapshot == before_verify_autofix_snapshot:
                    return self._pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=(
                            f"Promotion verify stagnation guard tripped: Auto-Fix round "
                            f"{round_num} made zero worktree changes after verification "
                            f"failure ({verify_cmd})."
                        ),
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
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

    def _fetch_remote_ci_log(self, pr: PullRequestInfo, *, fallback_head_sha: str) -> str:
        """Defensively fetch bounded failed CI logs when host checks failed."""
        if pr.checks_status != CheckStatus.FAILED:
            return ""
        getter = getattr(self.host, "get_failed_checks_log", None)
        if not callable(getter):
            return ""
        try:
            result = getter(
                pr_number=pr.number,
                head_sha=pr.head_sha or fallback_head_sha,
            )
        except Exception:
            return ""
        return result if isinstance(result, str) else ""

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

    def _enforce_spec_immutability(self, spec: SpecContract, original_raw: str) -> bool:
        spec_path = self.spec_store.resolve_spec_path(spec)
        if not spec_path.is_file():
            return False
        current = self.spec_store.get_spec(spec.id)
        if (
            current.allowed_paths != spec.allowed_paths
            or current.authorized_protected_paths != spec.authorized_protected_paths
        ):
            spec_path.write_text(original_raw, encoding="utf-8")
            return True
        return False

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
    ) -> tuple[RunRecord, bool]:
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

            try:
                coding_res = self.runner.run_coding(
                    CodingRequest(
                        run_id=run.id,
                        spec=spec,
                        worktree_path=worktree_path,
                        base_sha=base_sha,
                        round_num=round_num,
                        is_autofix=is_autofix,
                        prior_findings=prior_findings,
                        verify_failure_output=verify_failure_output,
                        timeout_sec=effective_timeout,
                        continuation_attempt=attempt,
                        continuation_context=continuation_context,
                    ),
                    active_lessons,
                )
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
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                        reason=violation_reason,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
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
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                        reason=stalled_reason,
                        suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    )
                    return paused, False

                # Priority 3: Bounded continuation when real progress occurred and budget remains
                if attempt < effective_max_continuations:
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
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=exhausted_reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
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
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=f"{stage_label} failed: {exc}",
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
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
            run = self.store.update_run(
                run.model_copy(update={duration_field: current_ms + coding_res.duration_ms})
            )
            return run, True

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
    ) -> ReviewResult:
        """Delegate a 0-Lessons review round to `ReviewOrchestrator`."""
        result = self.review_orchestrator.execute_review(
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
        original_spec_raw: str | None = None,
        immutability_spec: SpecContract | None = None,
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
        )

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
