"""Autonomous workflow state machine, Dispatch/Converge loops, bounded autofix, and recovery."""

from __future__ import annotations

import contextlib
import hashlib
import re
import shutil
import subprocess
import threading
from collections.abc import Callable, Collection, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from forgecruise.config import (
    HandoffMode,
    MergeFreshnessPolicy,
    PathOverlapPolicy,
    PrCreationMode,
    ProjectConfig,
    WorkerRole,
)
from forgecruise.handoff import (
    ClaimConflictError,
    ControlPlaneSyncer,
    GitStateChannel,
    HandoffError,
    _git_subprocess_env,
    _is_envelope_expired,
)
from forgecruise.harness.evidence import (
    build_evidence_brief,
    enrich_diff_stats,
    parse_unified_diff_stats,
    render_evidence_brief_markdown,
    smart_excerpt,
)
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    BaseSyncStrategy,
    CheckStatus,
    CodingRequest,
    CommandExecutionResult,
    DispatchMode,
    EvidenceBrief,
    FileDiffStat,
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
    split_unified_diff_by_file,
)
from forgecruise.runners.codex import RunnerTimeoutError
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import (
    GitRepoLocks,
    GitWorktreeSandbox,
    WorkspaceError,
    paths_may_overlap,
)

LessonProvider = Callable[[SpecContract], list[Lesson]]

DEFAULT_CLAIM_STALE_AFTER_SEC = 7200


class PathBoundaryViolationError(WorkspaceError):
    """Raised when `handoff_worktree` detects unauthorized or out-of-scope edits."""

    def __init__(self, boundary: PathBoundaryCheck) -> None:
        super().__init__(boundary.reason or "Path boundary violation")
        self.boundary = boundary


@dataclass(frozen=True)
class _DispatchOutcome:
    run: RunRecord
    envelope: HandoffEnvelope | None = None
    pr: PullRequestInfo | None = None
    worktree_path: Path | None = None
    base_sha: str | None = None
    reviewed_head_sha: str | None = None


@dataclass(frozen=True)
class _PendingWorkItem:
    spec: SpecContract
    action: str
    stage: str
    reason: str
    latest_run: RunRecord | None = None
    pr: PullRequestInfo | None = None
    handoff: HandoffEnvelope | None = None
    head_sha: str | None = None


def _step_id() -> str:
    return f"step-{uuid4().hex[:10]}"


def _excerpt(text: str, *, limit: int = 2400) -> str:
    if limit <= 0:
        return ""
    if limit == 2400:
        return smart_excerpt(text, head_chars=600, tail_chars=1800)
    head_chars = min(600, max(limit // 4, 1))
    tail_chars = max(limit - head_chars, 0)
    return smart_excerpt(text, head_chars=head_chars, tail_chars=tail_chars)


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


def _format_local_verify_failure(cmd_res: CommandExecutionResult) -> str:
    """Assemble local verify_cmd failure diagnostics before a PR exists."""
    local_header = f"[Local verify_cmd failed (exit={cmd_res.exit_code})]"
    local_body = cmd_res.combined_output.strip()
    return f"{local_header}\n{local_body}" if local_body else local_header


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


def _normalize_worker_role(
    worker_role: WorkerRole | str | None,
    default: WorkerRole,
) -> WorkerRole:
    if worker_role is None:
        return default
    if isinstance(worker_role, WorkerRole):
        return worker_role
    return WorkerRole(worker_role.strip().lower())


def _matches_owner(spec: SpecContract, owner_filter: str | None) -> bool:
    if owner_filter is None or not owner_filter.strip():
        return True
    if spec.owner is None or not spec.owner.strip():
        return False
    return spec.owner.strip().lower() == owner_filter.strip().lower()


class WorkflowEngine:
    """Single-writer orchestrator splitting execution into Dispatch (Stage 1) and Converge (2)."""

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
        self.repo_root = repo_root
        self.config = config
        self.spec_store = spec_store
        self.store = store
        self.sandbox = sandbox
        self.runner = runner
        self.host = host
        self.skeptic_verifier_runner = skeptic_verifier_runner
        self.review_runner = review_runner or runner
        self.converge_runner = converge_runner or runner
        self.converge_review_runner = (
            converge_review_runner or converge_runner or self.review_runner
        )
        self.handoff_channel = handoff_channel
        self.control_plane_syncer = control_plane_syncer
        self.project_id = (project_id or config.project_name).strip() or config.project_name
        self._lesson_provider: LessonProvider = lesson_provider or (lambda _spec: [])
        self._cli_flag = cli_project_flag
        self._git_bin = shutil.which("git") or "/usr/bin/git"
        self._claim_lock = threading.Lock()

        resolved_repo_locks = (
            repo_locks
            or getattr(sandbox, "repo_locks", None)
            or getattr(host, "repo_locks", None)
            or GitRepoLocks()
        )
        self.repo_locks: GitRepoLocks = resolved_repo_locks
        if hasattr(sandbox, "repo_locks"):
            sandbox.repo_locks = resolved_repo_locks
        if hasattr(host, "repo_locks"):
            host.repo_locks = resolved_repo_locks

        self._agent_call_semaphore: threading.Semaphore | None = agent_call_semaphore
        if self._agent_call_semaphore is None and config.max_concurrent_agent_calls is not None:
            self._agent_call_semaphore = threading.Semaphore(config.max_concurrent_agent_calls)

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

    def sync_specs(self) -> list[SpecContract]:
        """Synchronize filesystem Spec contracts into SQLite `specs_index`."""
        with self.spec_store.locked():
            specs = self.spec_store.list_specs(include_archived=True)
            self.store.sync_specs(specs)
            return specs

    def sync_control_plane(self) -> None:
        """Best-effort fast-forward Spec repo and pull `fc/state` when `git_state` is enabled."""
        if self.control_plane_syncer is not None:
            self.control_plane_syncer.sync_specs_branch()
        if self._handoff_enabled():
            assert self.handoff_channel is not None
            self.handoff_channel.pull()

    def _handoff_enabled(self) -> bool:
        return (
            self.config.handoff_mode == HandoffMode.GIT_STATE and self.handoff_channel is not None
        )

    def _channel_project_id(self) -> str | None:
        if self.handoff_channel is not None and self.handoff_channel.single_repo:
            return None
        return self.project_id

    def _read_handoff_envelopes(self, *, pull_first: bool = False) -> dict[str, HandoffEnvelope]:
        if not self._handoff_enabled():
            return {}
        assert self.handoff_channel is not None
        try:
            envelopes = self.handoff_channel.list_envelopes(
                project_id=self._channel_project_id(),
                pull_first=pull_first,
            )
        except HandoffError:
            return {}
        return {item.spec_id.upper(): item for item in envelopes}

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
        """Deterministically verify worktree edits against `allowed_paths` and `protected_paths`."""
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
        """Execute deterministic stage-appropriate verification inside `worktree_path`."""
        resolved_cmd = verify_cmd or self._resolve_verify_cmd(spec, stage=stage)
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
        prev_head_sha: str | None = None,
        prior_findings: list[ReviewFinding] | None = None,
        review_mode: ReviewMode | None = None,
    ) -> ReviewResult:
        """Execute 0-Lessons independent review over `worktree_path` via `ReviewOrchestrator`."""
        resolved_base = base_sha or self.sandbox.resolve_base_sha(worktree_path, spec.target_branch)
        head_sha = self.sandbox.get_head_sha(worktree_path)
        diff_text = self.sandbox.get_diff(worktree_path, resolved_base)
        boundary = self.sandbox.check_path_boundaries(worktree_path, resolved_base, spec)
        resolved_run_id = run_id or f"review-{uuid4().hex[:8]}"

        effective_policy = self.config.review_policy
        effective_round = round_num
        if review_mode == ReviewMode.FULL:
            effective_policy = effective_policy.model_copy(
                update={
                    "scope_policy": ReviewScopePolicy.FULL,
                    "shard_large_diffs": False,
                }
            )
        elif review_mode == ReviewMode.DELTA_VERIFY:
            effective_policy = effective_policy.model_copy(
                update={"scope_policy": ReviewScopePolicy.FROZEN_DELTA}
            )
            if prev_head_sha is not None and effective_round < 1:
                effective_round = 1
        elif review_mode == ReviewMode.SHARD:
            effective_policy = effective_policy.model_copy(update={"shard_large_diffs": True})

        return self._run_convergent_review(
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
            runner=runner,
            policy=effective_policy,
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
    ) -> HandoffEnvelope:
        """Verify paths, commit, push/open Bot PR, attach ref, and publish `ready_for_converge`."""
        envelope, _pr = self._handoff_worktree_with_pr(
            spec,
            worktree_path,
            base_sha=base_sha,
            branch_name=branch_name,
            commit_message=commit_message,
            coding_ms=coding_ms,
            local_review_ms=local_review_ms,
            dispatch_rounds=dispatch_rounds,
            lessons_used=lessons_used,
            ade_provider=ade_provider,
            ade_workspace_ref=ade_workspace_ref,
            ade_session_ref=ade_session_ref,
            reviewed_head_sha=reviewed_head_sha,
            review_profile=review_profile,
            verify_profile=verify_profile,
        )
        return envelope

    def _handoff_worktree_with_pr(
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
    ) -> tuple[HandoffEnvelope, PullRequestInfo | None]:
        resolved_base = base_sha or self.sandbox.resolve_base_sha(worktree_path, spec.target_branch)
        boundary = self.check_worktree_paths(spec, worktree_path, base_sha=resolved_base)
        if not boundary.passed:
            raise PathBoundaryViolationError(boundary)

        resolved_branch = branch_name or f"fc/{spec.id}-{spec.slug}"
        resolved_commit_msg = commit_message or f"{spec.kind.value}: {spec.title} ({spec.id})"
        head_sha = self.sandbox.commit_all(worktree_path, resolved_commit_msg)

        spec_sha = compute_spec_sha(spec)
        executor_host = self.config.resolved_host_id()
        eff_lessons = list(dict.fromkeys(lessons_used or []))
        eff_review_profile = review_profile or self._resolve_review_profile(stage="dispatch")
        eff_verify_profile = verify_profile or self._resolve_verify_profile(spec, stage="dispatch")
        wt_meta = self._safe_get_worktree_metadata(worktree_path)
        eff_ade_provider = ade_provider or wt_meta.get("ade_provider")
        eff_ade_workspace_ref = ade_workspace_ref or wt_meta.get("ade_workspace_ref")
        eff_ade_session_ref = ade_session_ref or wt_meta.get("ade_session_ref")

        pr_meta = PullRequestMetadata(
            spec_id=spec.id,
            spec_sha=spec_sha,
            owner=spec.owner,
            dispatch_host=executor_host,
            dispatch_rounds=dispatch_rounds,
            coding_ms=coding_ms,
            lessons_used=eff_lessons,
            review_profile=eff_review_profile,
            verify_profile=eff_verify_profile,
        )
        diff_stats = self._collect_diff_stats(worktree_path, resolved_base, spec)
        latest_run = self.store.get_latest_run_for_spec(spec.id)
        brief_for_pr: EvidenceBrief | None = None
        if latest_run is not None:
            brief_for_pr = self._persist_run_evidence(spec, latest_run, diff_stats=diff_stats)
        else:
            synthetic_run = RunRecord(
                id="handoff",
                spec_id=spec.id,
                phase=RunPhase.IN_REVIEW,
                branch_name=resolved_branch,
                target_branch=spec.target_branch,
                changed_files=boundary.changed_files,
            )
            brief_for_pr = build_evidence_brief(
                spec=spec,
                run=synthetic_run,
                steps=[],
                findings=[],
                diff_stats=diff_stats,
                protected_paths=self.config.protected_paths,
            )
        pr_body = self._render_pr_body(spec, pr_meta, brief=brief_for_pr, diff_stats=diff_stats)

        pr_info: PullRequestInfo | None = None
        pr_number: int | None = None
        pr_url: str | None = None
        if self.config.pr_creation_mode == PrCreationMode.LOCAL_BOT:
            pr_info = self.host.ensure_pull_request(
                spec=spec,
                branch_name=resolved_branch,
                target_branch=spec.target_branch,
                head_sha=head_sha,
                body=pr_body,
            )
            pr_number = pr_info.number
            pr_url = pr_info.url
            self._safe_attach_worktree_reference(worktree_path, url=pr_info.url)
            if isinstance(self.host, LocalGitAdapter) and self._handoff_enabled():
                self._push_target_branch_to_origin(worktree_path, resolved_branch, force=True)
        else:
            # shared_bot: push branch only; Converge host opens/updates Bot PR
            self._push_target_branch_to_origin(worktree_path, resolved_branch, force=True)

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
            reviewed_head_sha=reviewed_head_sha,
            review_profile=eff_review_profile,
            verify_profile=eff_verify_profile,
            dispatch_rounds=dispatch_rounds,
            coding_ms=coding_ms,
            local_review_ms=local_review_ms,
            lessons_used=eff_lessons,
            ade_provider=eff_ade_provider,
            ade_workspace_ref=eff_ade_workspace_ref,
            ade_session_ref=eff_ade_session_ref,
        )
        if self._handoff_enabled():
            assert self.handoff_channel is not None
            envelope = self.handoff_channel.publish_envelope(envelope)
        return envelope, pr_info

    def inspect_pending_work(
        self,
        *,
        spec_id: str | None = None,
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
    ) -> list[dict[str, Any]]:
        """Side-effect-free eligibility check mirroring `tick()`'s exact routing rules."""
        effective_role = _normalize_worker_role(worker_role, self.config.worker_role)
        effective_owner = (
            owner_filter.strip() or None if owner_filter is not None else self.config.owner_filter
        )
        normalized_spec_id = spec_id.strip().upper() if spec_id and spec_id.strip() else None

        specs = self.spec_store.list_specs(include_archived=True)
        envelopes = self._read_handoff_envelopes(pull_first=False)
        pending = self._collect_pending_work(
            specs=specs,
            envelopes_by_id=envelopes,
            effective_role=effective_role,
            effective_owner=effective_owner,
            normalized_spec_id=normalized_spec_id,
        )
        return [
            {
                "spec_id": item.spec.id,
                "title": item.spec.title,
                "kind": item.spec.kind.value,
                "action": item.action,
                "stage": item.stage,
                "target_branch": item.spec.target_branch,
                "owner": item.spec.owner,
                "dispatch_mode": item.spec.dispatch_mode.value,
                "pr_number": (
                    item.pr.number
                    if item.pr is not None
                    else (
                        item.handoff.pr_number
                        if item.handoff is not None
                        else (item.latest_run.pr_number if item.latest_run is not None else None)
                    )
                ),
                "head_sha": item.head_sha,
                "reason": item.reason,
            }
            for item in pending
        ]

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
                    self._safe_report_worktree_status(
                        run.worktree_path,
                        status="completed",
                        comment="Recovered already-merged PR on startup.",
                    )
                    self.sandbox.cleanup_worktree(Path(run.worktree_path))
                self.spec_store.archive_spec(run.spec_id)
                self._finalize_archived_spec(run.spec_id)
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
                else:
                    orphan_worktree = self.sandbox.worktree_path_for(run.spec_id)
                    if orphan_worktree.exists():
                        self.sandbox.cleanup_worktree(orphan_worktree)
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
                if self._handoff_enabled():
                    assert self.handoff_channel is not None
                    with contextlib.suppress(HandoffError):
                        envelope = self.handoff_channel.get_envelope(
                            self._channel_project_id(),
                            run.spec_id,
                            pull_first=True,
                        )
                        if (
                            envelope is not None
                            and envelope.executor_host == self.config.resolved_host_id()
                            and envelope.state
                            not in {HandoffState.MERGED, HandoffState.READY_FOR_CONVERGE}
                        ):
                            self.handoff_channel.clear_envelope(
                                self._channel_project_id(),
                                run.spec_id,
                            )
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
                self._safe_report_worktree_status(
                    run.worktree_path,
                    status="needs_human",
                    comment=reason,
                    needs_attention=True,
                )
                if self._handoff_enabled():
                    assert self.handoff_channel is not None
                    with contextlib.suppress(HandoffError):
                        envelope = self.handoff_channel.get_envelope(
                            self._channel_project_id(),
                            run.spec_id,
                            pull_first=True,
                        )
                        if (
                            envelope is None
                            or envelope.executor_host == self.config.resolved_host_id()
                        ):
                            if run.stage == RunStage.CONVERGE or (
                                existing_spec is not None and existing_spec.is_promotion
                            ):
                                recovery_stage = HandoffStage.CONVERGE
                            elif run.stage == RunStage.DISPATCH:
                                recovery_stage = HandoffStage.DISPATCH
                            elif envelope is not None and envelope.stage in {
                                HandoffStage.DISPATCH,
                                HandoffStage.CONVERGE,
                            }:
                                recovery_stage = envelope.stage
                            else:
                                recovery_stage = (
                                    HandoffStage.CONVERGE
                                    if run.pr_number is not None
                                    else HandoffStage.DISPATCH
                                )
                            if existing_spec is not None:
                                self._publish_handoff_state(
                                    spec=existing_spec,
                                    run=updated,
                                    stage=recovery_stage,
                                    state=HandoffState.NEEDS_HUMAN,
                                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                                    reason=reason,
                                    error_excerpt=reason,
                                )
                            elif envelope is not None:
                                self.handoff_channel.publish_envelope(
                                    envelope.model_copy(
                                        update={
                                            "stage": recovery_stage,
                                            "state": HandoffState.NEEDS_HUMAN,
                                            "gate": NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                                            "reason": reason,
                                            "error_excerpt": reason,
                                            "updated_at": utc_now_iso(),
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
    # Orchestration Tick, Exclusivity Primitives & Role/Owner Routing
    # ------------------------------------------------------------------

    @staticmethod
    def sort_dispatch_candidates(specs: Sequence[SpecContract]) -> list[SpecContract]:
        """Return candidate Specs ordered deterministically by Spec ID."""
        return sorted(specs, key=lambda item: item.id)

    @staticmethod
    def has_branch_promotion_conflict(
        candidate: SpecContract,
        running_specs: Sequence[SpecContract],
    ) -> bool:
        """Enforce bidirectional mutual exclusion on Promotion source branches."""
        for active in running_specs:
            if active.id == candidate.id:
                continue
            if (
                candidate.is_promotion
                and candidate.promote_from
                and (
                    active.target_branch == candidate.promote_from
                    or active.promote_from == candidate.promote_from
                )
            ):
                return True
            if (
                active.is_promotion
                and active.promote_from
                and (
                    candidate.target_branch == active.promote_from
                    or candidate.promote_from == active.promote_from
                )
            ):
                return True
        return False

    def find_path_overlap_conflict(
        self,
        candidate: SpecContract,
        running_specs: Sequence[SpecContract],
    ) -> str | None:
        """Return the conflicting active Spec ID when `path_overlap_policy=defer` triggers."""
        if self.config.path_overlap_policy != PathOverlapPolicy.DEFER:
            return None
        if candidate.is_promotion:
            return None
        for active in running_specs:
            if active.id == candidate.id or active.is_promotion:
                continue
            if active.target_branch != candidate.target_branch:
                continue
            if paths_may_overlap(candidate.allowed_paths, active.allowed_paths):
                return active.id
        return None

    def _list_active_runs(self) -> list[RunRecord]:
        return [
            run
            for run in self.store.list_runs(
                phases=[phase for phase in RunPhase if phase.is_transient]
            )
            if not (run.stage == RunStage.DISPATCH and run.finished_at is not None)
        ]

    def _transition_spec_review_gates(
        self,
        *,
        specs: list[SpecContract],
        effective_role: WorkerRole,
        effective_owner: str | None,
        normalized_spec_id: str | None,
    ) -> list[SpecContract]:
        transitioned = False
        for spec in specs:
            if normalized_spec_id and spec.id != normalized_spec_id:
                continue
            if not _matches_owner(spec, effective_owner):
                continue
            if spec.archived or spec.status != SpecStatus.READY:
                continue
            if spec.is_promotion and effective_role == WorkerRole.DISPATCH:
                continue
            if not spec.is_promotion and not self._matches_dispatch_mode(spec, effective_role):
                continue
            latest = self.store.get_latest_run_for_spec(spec.id)
            if latest is not None and (
                latest.phase.is_transient or latest.phase == RunPhase.NEEDS_HUMAN
            ):
                continue
            if spec.spec_review and not spec.spec_approved:
                self.spec_store.set_status(spec.id, SpecStatus.REVIEW_REQUIRED)
                self.store.append_event(
                    "spec.review_required",
                    f"Spec {spec.id} requires human spec approval before execution.",
                    spec_id=spec.id,
                )
                transitioned = True
        if transitioned:
            return self.sync_specs()
        return specs

    def poll_approved_prs(
        self,
        *,
        spec_id: str | None = None,
        exclude_spec_ids: Collection[str] | None = None,
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
    ) -> list[RunRecord]:
        """Check awaiting-approval PRs outside `exclude_spec_ids` and land ready/merged ones."""
        effective_role = _normalize_worker_role(worker_role, self.config.worker_role)
        if effective_role not in {WorkerRole.ALL, WorkerRole.CONVERGE}:
            return []

        effective_owner = (
            owner_filter.strip() or None if owner_filter is not None else self.config.owner_filter
        )
        normalized_spec_id = spec_id.strip().upper() if spec_id and spec_id.strip() else None
        excluded = {item.strip().upper() for item in (exclude_spec_ids or ()) if item.strip()}

        specs = self.sync_specs()
        processed: list[RunRecord] = []

        for spec in specs:
            if normalized_spec_id and spec.id != normalized_spec_id:
                continue
            if spec.id in excluded:
                continue
            if not _matches_owner(spec, effective_owner):
                continue
            if spec.archived or spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED}:
                continue

            latest = self.store.get_latest_run_for_spec(spec.id)
            if latest is None or latest.phase != RunPhase.NEEDS_HUMAN:
                continue

            if latest.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL:
                pr = self.host.get_pull_request(
                    branch_name=latest.branch_name,
                    pr_number=latest.pr_number,
                )
                if pr is None:
                    continue
                if pr.state == PullRequestState.MERGED:
                    processed.append(self._record_external_merge(spec, latest, pr))
                elif (
                    not spec.is_promotion
                    and pr.state == PullRequestState.OPEN
                    and latest.head_sha
                    and (live_sha := self._resolve_live_pr_head_sha(latest.branch_name, pr))
                    and live_sha != latest.head_sha
                ):
                    # New commits pushed to the PR branch; defer to converge re-evaluation
                    continue
                elif self._is_pr_ready_to_merge(spec.target_branch, pr):
                    processed.append(self._complete_merge(spec, latest, pr))
                continue

            if not spec.is_promotion and latest.pr_number is not None:
                pr = self.host.get_pull_request(
                    branch_name=latest.branch_name,
                    pr_number=latest.pr_number,
                )
                if pr is not None and pr.state == PullRequestState.MERGED:
                    processed.append(self._record_external_merge(spec, latest, pr))

        return processed

    def select_dispatchable_specs(
        self,
        *,
        max_slots: int,
        spec_id: str | None = None,
        in_flight_specs: Sequence[SpecContract] | None = None,
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
    ) -> tuple[list[SpecContract], list[tuple[str, str]]]:
        """Select up to `max_slots` eligible Specs honoring role, promotion, and path rules."""
        if max_slots <= 0:
            return [], []

        effective_role = _normalize_worker_role(worker_role, self.config.worker_role)
        effective_owner = (
            owner_filter.strip() or None if owner_filter is not None else self.config.owner_filter
        )
        normalized_spec_id = spec_id.strip().upper() if spec_id and spec_id.strip() else None

        specs = self.sync_specs()
        specs = self._transition_spec_review_gates(
            specs=specs,
            effective_role=effective_role,
            effective_owner=effective_owner,
            normalized_spec_id=normalized_spec_id,
        )
        specs_by_id = {item.id: item for item in specs}
        envelopes = self._read_handoff_envelopes(pull_first=False)
        pending = self._collect_pending_work(
            specs=specs,
            envelopes_by_id=envelopes,
            effective_role=effective_role,
            effective_owner=effective_owner,
            normalized_spec_id=normalized_spec_id,
        )

        merge_actions = {"record_external_merge", "complete_merge"}
        executable_specs = [item.spec for item in pending if item.action not in merge_actions]

        running_by_id: dict[str, SpecContract] = {}
        for active_spec in in_flight_specs or ():
            running_by_id[active_spec.id] = active_spec
        for active_run in self._list_active_runs():
            if active_run.spec_id not in running_by_id:
                spec_obj = specs_by_id.get(active_run.spec_id)
                if spec_obj is not None:
                    running_by_id[spec_obj.id] = spec_obj
        running_specs = list(running_by_id.values())

        selected: list[SpecContract] = []
        deferred_reasons: list[tuple[str, str]] = []

        for candidate in self.sort_dispatch_candidates(executable_specs):
            if len(selected) >= max_slots:
                break
            if candidate.id in running_by_id:
                continue

            active_pool = [*running_specs, *selected]
            if self.has_branch_promotion_conflict(candidate, active_pool):
                branch_label = candidate.promote_from or candidate.target_branch
                deferred_reasons.append(
                    (
                        candidate.id,
                        f"Deferred due to Promotion branch exclusivity on {branch_label!r}.",
                    )
                )
                continue

            if normalized_spec_id is None:
                overlap_id = self.find_path_overlap_conflict(candidate, active_pool)
                if overlap_id is not None:
                    deferred_reasons.append(
                        (
                            candidate.id,
                            f"Deferred due to allowed_paths overlap with active Spec "
                            f"{overlap_id} on {candidate.target_branch!r}.",
                        )
                    )
                    continue

            selected.append(candidate)

        return selected, deferred_reasons

    def _resolve_claim_stage(
        self,
        spec: SpecContract,
        *,
        effective_role: WorkerRole,
        envelopes_by_id: dict[str, HandoffEnvelope] | None = None,
    ) -> RunStage:
        if spec.is_promotion:
            return RunStage.CONVERGE
        if effective_role == WorkerRole.DISPATCH:
            return RunStage.DISPATCH
        if effective_role == WorkerRole.CONVERGE:
            return RunStage.CONVERGE

        # WorkerRole.ALL: distinguish Converge pickup (handoff / manual push / completed dispatch)
        envelopes = (
            envelopes_by_id
            if envelopes_by_id is not None
            else self._read_handoff_envelopes(pull_first=False)
        )
        envelope = envelopes.get(spec.id.upper())
        latest = self.store.get_latest_run_for_spec(spec.id)

        if (
            latest is not None
            and latest.phase == RunPhase.NEEDS_HUMAN
            and latest.pr_number is not None
            and latest.head_sha
        ):
            pr = self.host.get_pull_request(
                branch_name=latest.branch_name,
                pr_number=latest.pr_number,
            )
            if (
                pr is not None
                and pr.state == PullRequestState.OPEN
                and (live_sha := self._resolve_live_pr_head_sha(latest.branch_name, pr))
                and live_sha != latest.head_sha
            ):
                return RunStage.CONVERGE

        if envelope is not None and envelope.state == HandoffState.READY_FOR_CONVERGE:
            return RunStage.CONVERGE

        if (
            not self._handoff_enabled()
            and latest is not None
            and latest.stage == RunStage.DISPATCH
            and latest.finished_at is not None
            and latest.phase.is_transient
        ):
            return RunStage.CONVERGE

        return RunStage.FULL

    def _can_resume_existing_run_for_claim(
        self,
        spec: SpecContract,
        *,
        stage: RunStage,
        latest: RunRecord,
    ) -> bool:
        if (
            latest.stage == RunStage.DISPATCH
            and latest.finished_at is not None
            and latest.phase.is_transient
        ):
            if stage == RunStage.CONVERGE:
                return True
            if stage in {RunStage.DISPATCH, RunStage.FULL} and self._handoff_enabled():
                envelopes = self._read_handoff_envelopes(pull_first=False)
                return spec.id.upper() not in envelopes

        if (
            stage == RunStage.CONVERGE
            and not spec.is_promotion
            and latest.phase == RunPhase.NEEDS_HUMAN
        ):
            if latest.pr_number is not None and latest.head_sha:
                pr = self.host.get_pull_request(
                    branch_name=latest.branch_name,
                    pr_number=latest.pr_number,
                )
                if (
                    pr is not None
                    and pr.state == PullRequestState.OPEN
                    and (live_sha := self._resolve_live_pr_head_sha(latest.branch_name, pr))
                    and live_sha != latest.head_sha
                ):
                    return True
            envelopes = self._read_handoff_envelopes(pull_first=False)
            envelope = envelopes.get(spec.id.upper())
            if envelope is not None and envelope.state == HandoffState.READY_FOR_CONVERGE:
                already_paused_same_head = (
                    latest.head_sha is not None
                    and envelope.head_sha is not None
                    and latest.head_sha == envelope.head_sha
                )
                if not already_paused_same_head:
                    return True

        return False

    def claim_spec_run(
        self,
        spec: SpecContract,
        *,
        stage: RunStage = RunStage.FULL,
    ) -> tuple[RunRecord, list[Lesson]] | None:
        """Atomically claim `spec`, allocate a `RunRecord`, sync specs, and emit `run.started`."""
        executor_host = self.config.resolved_host_id()
        if spec.is_promotion:
            if not spec.promote_from:
                raise ValueError(f"Spec {spec.id} is not a Promotion Spec (promote_from is unset)")
            effective_stage = RunStage.CONVERGE
            phase = RunPhase.VERIFYING
            branch_name = spec.promote_from
            max_autofix_rounds = (
                self.config.max_autofix_rounds if self.config.promotion_autofix else 0
            )
            active_lessons: list[Lesson] = []
            lesson_ids: list[str] = []
        else:
            effective_stage = stage
            branch_name = f"fc/{spec.id}-{spec.slug}"
            active_lessons = self._lesson_provider(spec)
            lesson_ids = [lesson.id for lesson in active_lessons]
            if effective_stage == RunStage.DISPATCH:
                phase = RunPhase.CODING
                max_autofix_rounds = self.config.max_dispatch_autofix_rounds
            elif effective_stage == RunStage.CONVERGE:
                phase = RunPhase.IN_REVIEW
                max_autofix_rounds = self.config.max_autofix_rounds
            else:
                phase = RunPhase.CODING
                max_autofix_rounds = self.config.max_autofix_rounds

        with self._claim_lock:
            run = self.store.claim_and_create_run(
                spec_id=spec.id,
                phase=phase,
                branch_name=branch_name,
                target_branch=spec.target_branch,
                max_autofix_rounds=max_autofix_rounds,
                lessons_used=lesson_ids,
                stage=effective_stage,
                executor_host=executor_host,
            )
            if run is None:
                latest = self.store.get_latest_run_for_spec(spec.id)
                if latest is None or not self._can_resume_existing_run_for_claim(
                    spec,
                    stage=effective_stage,
                    latest=latest,
                ):
                    return None
                run = RunRecord(
                    id=self.store.next_run_id(),
                    spec_id=spec.id,
                    phase=phase,
                    stage=effective_stage,
                    branch_name=branch_name,
                    target_branch=spec.target_branch,
                    max_autofix_rounds=max_autofix_rounds,
                    executor_host=executor_host,
                    lessons_used=lesson_ids,
                )
                self.store.create_run(run)

        self.sync_specs()
        if spec.is_promotion:
            self.store.append_event(
                "run.started",
                (
                    f"Started promotion run {run.id} for {spec.id} "
                    f"({branch_name} -> {spec.target_branch})."
                ),
                spec_id=spec.id,
                run_id=run.id,
                payload={
                    "branch": branch_name,
                    "target_branch": spec.target_branch,
                    "promotion": True,
                },
            )
        else:
            self.store.append_event(
                "run.started",
                f"Started autonomous run {run.id} for {spec.id}.",
                spec_id=spec.id,
                run_id=run.id,
                payload={
                    "stage": effective_stage.value,
                    "branch": branch_name,
                    "lessons": lesson_ids,
                    "executor_host": executor_host,
                },
            )
        return run, active_lessons

    def run_claimed_spec(
        self,
        spec: SpecContract,
        run: RunRecord,
        active_lessons: list[Lesson] | None = None,
        *,
        stop_event: threading.Event | None = None,
        worker_role: WorkerRole | str | None = None,
    ) -> RunRecord:
        """Dispatch a pre-claimed `RunRecord` to the matching execution state machine."""
        effective_role = _normalize_worker_role(worker_role, self.config.worker_role)
        if spec.is_promotion:
            return self.execute_promotion(
                spec,
                claimed_run=run,
                stop_event=stop_event,
            )
        if run.stage == RunStage.DISPATCH:
            return self.dispatch_spec(
                spec,
                claimed_run=run,
                active_lessons=active_lessons,
                stop_event=stop_event,
            )
        if run.stage == RunStage.CONVERGE:
            return self.converge_spec(
                spec,
                worker_role=effective_role,
                claimed_run=run,
                active_lessons=active_lessons,
                stop_event=stop_event,
            )
        return self.execute_spec(
            spec,
            worker_role=effective_role,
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
        """Run one wave-parallel orchestration cycle honoring role, exclusivity, and budget."""
        effective_role = _normalize_worker_role(worker_role, self.config.worker_role)
        effective_owner = (
            owner_filter.strip() or None if owner_filter is not None else self.config.owner_filter
        )
        normalized_spec_id = spec_id.strip().upper() if spec_id and spec_id.strip() else None

        if self._handoff_enabled():
            self.sync_control_plane()
            self._fetch_target_origin()

        # 1. Poll awaiting-approval / externally merged PRs first (do not consume slots)
        processed = self.poll_approved_prs(
            spec_id=normalized_spec_id,
            worker_role=effective_role,
            owner_filter=effective_owner,
        )

        # 2. Compute remaining concurrency budget and dispatch in waves
        active_count = len(self._list_active_runs())
        remaining_budget = (
            1
            if normalized_spec_id is not None
            else max(0, self.config.max_concurrent_runs - active_count)
        )
        handled_ids: set[str] = {run.spec_id for run in processed}

        def _execute_claimed(
            spec_item: SpecContract,
            run_item: RunRecord,
            lessons_item: list[Lesson],
        ) -> RunRecord | None:
            try:
                return self.run_claimed_spec(
                    spec_item,
                    run_item,
                    lessons_item,
                    worker_role=effective_role,
                )
            except ClaimConflictError:
                return None

        while remaining_budget > 0:
            selected, _deferred = self.select_dispatchable_specs(
                max_slots=remaining_budget,
                spec_id=normalized_spec_id,
                worker_role=effective_role,
                owner_filter=effective_owner,
            )
            if not selected:
                break

            envelopes = self._read_handoff_envelopes(pull_first=False)
            claimed: list[tuple[SpecContract, RunRecord, list[Lesson]]] = []
            for candidate in selected:
                if candidate.id in handled_ids:
                    continue
                claim_stage = self._resolve_claim_stage(
                    candidate,
                    effective_role=effective_role,
                    envelopes_by_id=envelopes,
                )
                claim_result = self.claim_spec_run(candidate, stage=claim_stage)
                if claim_result is None:
                    continue
                run_record, active_lessons = claim_result
                claimed.append((candidate, run_record, active_lessons))
                handled_ids.add(candidate.id)

            if not claimed:
                break

            if len(claimed) == 1:
                spec_item, run_item, lessons_item = claimed[0]
                finished = _execute_claimed(spec_item, run_item, lessons_item)
                if finished is not None:
                    processed.append(finished)
            else:
                max_workers = max(1, min(len(claimed), self.config.max_concurrent_runs))
                with ThreadPoolExecutor(
                    max_workers=max_workers,
                    thread_name_prefix="fc-worker",
                ) as executor:
                    futures = [
                        executor.submit(_execute_claimed, spec_item, run_item, lessons_item)
                        for spec_item, run_item, lessons_item in claimed
                    ]
                    for fut in futures:
                        finished = fut.result()
                        if finished is not None:
                            processed.append(finished)

            remaining_budget -= len(claimed)
            if normalized_spec_id is not None:
                break

        return processed

    def _matches_dispatch_mode(self, spec: SpecContract, effective_role: WorkerRole) -> bool:
        if effective_role == WorkerRole.CONVERGE:
            return False
        if effective_role == WorkerRole.DISPATCH:
            return spec.dispatch_mode in {DispatchMode.LOCAL, DispatchMode.ANY}
        if self.config.handoff_mode == HandoffMode.GIT_STATE:
            return spec.dispatch_mode in {DispatchMode.SHARED, DispatchMode.ANY}
        return True

    def _collect_pending_work(
        self,
        *,
        specs: list[SpecContract],
        envelopes_by_id: dict[str, HandoffEnvelope],
        effective_role: WorkerRole,
        effective_owner: str | None,
        normalized_spec_id: str | None,
    ) -> list[_PendingWorkItem]:
        by_id = {spec.id: spec for spec in specs}
        items: list[_PendingWorkItem] = []
        queued_ids: set[str] = set()

        # Phase 1: Converge-owned items (approvals, manual-push resumes, ready_for_converge)
        if effective_role in {WorkerRole.ALL, WorkerRole.CONVERGE}:
            for spec in specs:
                if normalized_spec_id and spec.id != normalized_spec_id:
                    continue
                if not _matches_owner(spec, effective_owner):
                    continue
                if spec.archived or spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED}:
                    continue

                latest = self.store.get_latest_run_for_spec(spec.id)
                envelope = envelopes_by_id.get(spec.id.upper())

                # 1a. Awaiting PR approval (both regular and Promotion Specs)
                if (
                    latest is not None
                    and latest.phase == RunPhase.NEEDS_HUMAN
                    and latest.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
                ):
                    pr = self.host.get_pull_request(
                        branch_name=latest.branch_name,
                        pr_number=latest.pr_number,
                    )
                    if pr is None:
                        continue
                    if pr.state == PullRequestState.MERGED:
                        items.append(
                            _PendingWorkItem(
                                spec=spec,
                                action="record_external_merge",
                                stage="converge",
                                reason=f"PR #{pr.number} was merged externally.",
                                latest_run=latest,
                                pr=pr,
                                handoff=envelope,
                                head_sha=pr.head_sha,
                            )
                        )
                        queued_ids.add(spec.id)
                    elif (
                        not spec.is_promotion
                        and pr.state == PullRequestState.OPEN
                        and latest.head_sha
                        and (live_sha := self._resolve_live_pr_head_sha(latest.branch_name, pr))
                        and live_sha != latest.head_sha
                    ):
                        items.append(
                            _PendingWorkItem(
                                spec=spec,
                                action="converge",
                                stage="converge",
                                reason=(
                                    f"PR #{pr.number} head_sha advanced "
                                    f"({latest.head_sha[:8]} -> {live_sha[:8]})."
                                ),
                                latest_run=latest,
                                pr=pr,
                                handoff=envelope,
                                head_sha=live_sha,
                            )
                        )
                        queued_ids.add(spec.id)
                    elif self._is_pr_ready_to_merge(spec.target_branch, pr):
                        items.append(
                            _PendingWorkItem(
                                spec=spec,
                                action="complete_merge",
                                stage="converge",
                                reason=f"PR #{pr.number} is approved and checks are green.",
                                latest_run=latest,
                                pr=pr,
                                handoff=envelope,
                                head_sha=pr.head_sha,
                            )
                        )
                        queued_ids.add(spec.id)
                    continue

                if spec.is_promotion:
                    continue

                # 1b. Paused Converge/Full run with open PR whose head_sha advanced after push
                if (
                    latest is not None
                    and latest.phase == RunPhase.NEEDS_HUMAN
                    and latest.pr_number is not None
                ):
                    pr = self.host.get_pull_request(
                        branch_name=latest.branch_name,
                        pr_number=latest.pr_number,
                    )
                    if pr is None:
                        continue
                    if pr.state == PullRequestState.MERGED:
                        items.append(
                            _PendingWorkItem(
                                spec=spec,
                                action="record_external_merge",
                                stage="converge",
                                reason=f"PR #{pr.number} was merged externally.",
                                latest_run=latest,
                                pr=pr,
                                handoff=envelope,
                                head_sha=pr.head_sha,
                            )
                        )
                        queued_ids.add(spec.id)
                        continue
                    if pr.state == PullRequestState.OPEN and latest.head_sha:
                        live_sha = self._resolve_live_pr_head_sha(latest.branch_name, pr)
                        if live_sha and live_sha != latest.head_sha:
                            items.append(
                                _PendingWorkItem(
                                    spec=spec,
                                    action="converge",
                                    stage="converge",
                                    reason=(
                                        f"Detected manual push on PR #{pr.number} "
                                        f"({latest.head_sha[:8]} -> {live_sha[:8]})."
                                    ),
                                    latest_run=latest,
                                    pr=pr,
                                    handoff=envelope,
                                    head_sha=live_sha,
                                )
                            )
                            queued_ids.add(spec.id)
                    continue

                # 1c. Handoff envelope marked ready_for_converge on fc/state
                if envelope is not None and envelope.state == HandoffState.READY_FOR_CONVERGE:
                    in_flight = (
                        latest is not None
                        and latest.phase.is_transient
                        and not (
                            latest.stage == RunStage.DISPATCH and latest.finished_at is not None
                        )
                    )
                    already_paused_same_head = (
                        latest is not None
                        and latest.phase == RunPhase.NEEDS_HUMAN
                        and latest.head_sha is not None
                        and envelope.head_sha is not None
                        and latest.head_sha == envelope.head_sha
                    )
                    if not in_flight and not already_paused_same_head:
                        items.append(
                            _PendingWorkItem(
                                spec=spec,
                                action="converge",
                                stage="converge",
                                reason=(
                                    f"Handoff ready_for_converge from {envelope.executor_host}."
                                ),
                                latest_run=latest,
                                handoff=envelope,
                                head_sha=envelope.head_sha,
                            )
                        )
                        queued_ids.add(spec.id)
                    continue

                # 1d. Completed same-host Dispatch waiting for Converge (non-git_state mode)
                if (
                    not self._handoff_enabled()
                    and latest is not None
                    and latest.stage == RunStage.DISPATCH
                    and latest.finished_at is not None
                    and latest.phase.is_transient
                ):
                    items.append(
                        _PendingWorkItem(
                            spec=spec,
                            action="converge",
                            stage="converge",
                            reason="Completed same-host dispatch waiting for converge.",
                            latest_run=latest,
                            handoff=envelope,
                            head_sha=latest.head_sha,
                        )
                    )
                    queued_ids.add(spec.id)
                    continue

                # 1e. Dedicated converge host picking up an open fc/<ID>-<slug> PR without fc/state
                if (
                    effective_role == WorkerRole.CONVERGE
                    and latest is None
                    and envelope is None
                    and spec.status == SpecStatus.READY
                    and not (spec.spec_review and not spec.spec_approved)
                ):
                    branch_name = f"fc/{spec.id}-{spec.slug}"
                    pr = self.host.get_pull_request(branch_name=branch_name)
                    if pr is not None and pr.state == PullRequestState.OPEN:
                        deps_merged = all(
                            dep_id in by_id and by_id[dep_id].status == SpecStatus.MERGED
                            for dep_id in spec.depends_on
                        )
                        if deps_merged:
                            items.append(
                                _PendingWorkItem(
                                    spec=spec,
                                    action="converge",
                                    stage="converge",
                                    reason=f"Open PR #{pr.number} awaiting converge.",
                                    pr=pr,
                                    head_sha=pr.head_sha,
                                )
                            )
                            queued_ids.add(spec.id)

        # Phase 2: Ready Specs eligible for Promotion, Dispatch, or Solo Full Execution
        for spec in specs:
            if spec.id in queued_ids:
                continue
            if normalized_spec_id and spec.id != normalized_spec_id:
                continue
            if not _matches_owner(spec, effective_owner):
                continue
            if spec.archived or spec.status != SpecStatus.READY:
                continue

            envelope = envelopes_by_id.get(spec.id.upper())
            latest = self.store.get_latest_run_for_spec(spec.id)
            completed_dispatch_cleared_on_state = (
                self._handoff_enabled()
                and envelope is None
                and latest is not None
                and latest.stage == RunStage.DISPATCH
                and latest.finished_at is not None
            )
            if (
                latest is not None
                and not completed_dispatch_cleared_on_state
                and (latest.phase.is_transient or latest.phase == RunPhase.NEEDS_HUMAN)
            ):
                continue

            if spec.spec_review and not spec.spec_approved:
                continue

            deps_merged = all(
                dep_id in by_id and by_id[dep_id].status == SpecStatus.MERGED
                for dep_id in spec.depends_on
            )
            if not deps_merged:
                continue

            if spec.is_promotion:
                if effective_role not in {WorkerRole.ALL, WorkerRole.CONVERGE}:
                    continue
                if not self._is_promotion_drained(spec, specs):
                    continue
                items.append(
                    _PendingWorkItem(
                        spec=spec,
                        action="promotion",
                        stage="converge",
                        reason=(
                            f"Promotion branch {spec.promote_from!r} drained and ready for "
                            f"promotion into {spec.target_branch!r}."
                        ),
                    )
                )
                queued_ids.add(spec.id)
                continue

            if not self._matches_dispatch_mode(spec, effective_role):
                continue

            if envelope is not None:
                if envelope.state in {
                    HandoffState.NEEDS_HUMAN,
                    HandoffState.READY_FOR_CONVERGE,
                    HandoffState.MERGED,
                }:
                    continue
                if envelope.state in {
                    HandoffState.CLAIMING,
                    HandoffState.RUNNING,
                    HandoffState.CONVERGING,
                } and not _is_envelope_expired(
                    envelope, stale_after_sec=DEFAULT_CLAIM_STALE_AFTER_SEC
                ):
                    continue

            action = "dispatch" if effective_role == WorkerRole.DISPATCH else "execute"
            reason = (
                f"Ready for local dispatch ({spec.dispatch_mode.value})."
                if action == "dispatch"
                else f"Ready for full autonomous execution ({spec.dispatch_mode.value})."
            )
            items.append(
                _PendingWorkItem(
                    spec=spec,
                    action=action,
                    stage="dispatch",
                    reason=reason,
                )
            )
            queued_ids.add(spec.id)

        return items

    # ------------------------------------------------------------------
    # Stage 1: Dispatch Inner Producer Loop
    # ------------------------------------------------------------------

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

    # ------------------------------------------------------------------
    # Stage 2: Converge Outer Integration & Governance Loop
    # ------------------------------------------------------------------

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
            brief_for_pr = self._persist_run_evidence(spec, run, diff_stats=diff_stats)
            pr_body = self._render_pr_body(spec, pr_meta, brief=brief_for_pr, diff_stats=diff_stats)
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
                brief_for_pr = self._persist_run_evidence(spec, run, diff_stats=diff_stats)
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
                            spec, pr_meta, brief=brief_for_pr, diff_stats=diff_stats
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

            # Authoritative Verification + Host CI Check Rollup
            run = self._set_run_phase(run, RunPhase.VERIFYING)
            verify_step: TimelineStep | None = None
            if skip_local_review_and_verify:
                cmd_res = CommandExecutionResult(
                    command=converge_verify_cmd,
                    exit_code=0,
                    stdout="",
                    stderr="",
                    duration_ms=0,
                )
            else:
                recheck = self.check_worktree_paths(spec, worktree_path, base_sha=base_sha)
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
                verify_step = self.store.add_step(
                    TimelineStep(
                        id=_step_id(),
                        run_id=run.id,
                        round_num=step_round,
                        kind=StepKind.VERIFY,
                        status=StepStatus.RUNNING,
                        summary=f"Executing verify_cmd: {converge_verify_cmd}",
                    )
                )
                cmd_res = self.verify_worktree(
                    spec,
                    worktree_path,
                    stage="converge",
                    verify_cmd=converge_verify_cmd,
                )

            refreshed_pr = (
                self.host.get_pull_request(
                    branch_name=branch_name,
                    pr_number=current_pr.number,
                )
                or current_pr
            )
            if refreshed_pr.state == PullRequestState.MERGED:
                return self._record_external_merge(spec, run, refreshed_pr)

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
                f"Verification passed ({converge_verify_cmd}) and host checks {checks_val}"
                if verify_ok
                else f"Verification failed (exit={cmd_res.exit_code}, checks={checks_val})"
            )
            if verify_step is not None:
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
            elif not verify_ok:
                # Same-host local verify was already green, but remote CI checks failed
                now_ts = utc_now_iso()
                self.store.add_step(
                    TimelineStep(
                        id=_step_id(),
                        run_id=run.id,
                        round_num=step_round,
                        kind=StepKind.VERIFY,
                        status=StepStatus.FAILED,
                        summary=verify_summary,
                        duration_ms=0,
                        output_excerpt=_excerpt(failure_log),
                        started_at=now_ts,
                        finished_at=now_ts,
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
                    handoff_stage=handoff_stage,
                    error_excerpt=conflict_msg,
                )

            if not verify_ok:
                verify_fingerprint = _normalize_verify_failure_fingerprint(failure_log)
                if (
                    verify_fingerprint
                    and last_verify_failure_fingerprint is not None
                    and verify_fingerprint == last_verify_failure_fingerprint
                ):
                    reason = (
                        "Verify stagnation guard tripped: identical verification/CI failure "
                        f"repeated across consecutive rounds (round {converge_round}, "
                        f"fingerprint={verify_fingerprint[:12]})."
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

                if converge_round >= self.config.max_autofix_rounds:
                    reason = (
                        f"Circuit breaker tripped: verification failed after "
                        f"{converge_round} autofix round(s) ({converge_verify_cmd})."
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
                        f"Graceful shutdown requested before starting verify Auto-Fix round "
                        f"{step_round + 1} for {spec.id}."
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
                converge_round += 1
                step_round += 1
                before_verify_autofix_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
                run, ok = self._execute_autofix_round(
                    spec=spec,
                    run=run,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    round_num=step_round,
                    active_lessons=resolved_lessons,
                    prior_findings=[],
                    verify_failure_output=failure_log,
                    original_spec_raw=original_spec_raw,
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
                        f"Verify stagnation guard tripped: Auto-Fix round {converge_round} made "
                        f"zero worktree changes after verification failure ({converge_verify_cmd})."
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

            # All checks & independent review green -> enforce Gate #4 / CI checks gate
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
                    handoff_stage=handoff_stage,
                )

            # Per-Branch Merge Queue & Pre-Merge Freshness Guard
            self.store.append_event(
                "run.merge_queued",
                f"Queued {spec.id} (PR #{refreshed_pr.number}) for merge into "
                f"{spec.target_branch!r}.",
                spec_id=spec.id,
                run_id=run.id,
                payload={"target_branch": spec.target_branch},
            )

            drift_conflict_reason: str | None = None
            drift_verify_failure: str | None = None
            with self.repo_locks.merge_branch(spec.target_branch):
                current_target_sha = self.sandbox.resolve_branch_sha(spec.target_branch)
                target_unchanged = current_target_sha == base_sha or self.sandbox.is_ancestor(
                    current_target_sha, branch_name
                )
                if target_unchanged:
                    return self._complete_merge(spec, run, refreshed_pr)

                # Drift path: target_branch moved ahead since base_sha
                try:
                    mergeable, conflict_files, _commits_ahead = (
                        self.sandbox.check_branch_mergeability(branch_name, spec.target_branch)
                    )
                except WorkspaceError as exc:
                    drift_conflict_reason = (
                        f"Failed to check mergeability for {spec.id} against updated "
                        f"{spec.target_branch!r}: {exc}"
                    )
                else:
                    if not mergeable:
                        files_text = (
                            ", ".join(conflict_files)
                            if conflict_files
                            else "(unresolved conflicts)"
                        )
                        drift_conflict_reason = (
                            f"Target branch {spec.target_branch!r} advanced with Git merge "
                            f"conflicts for {spec.id} in: {files_text}"
                        )
                    elif self.config.merge_freshness_policy == MergeFreshnessPolicy.MERGE_IF_CLEAN:
                        return self._complete_merge(spec, run, refreshed_pr)
                    else:
                        # MergeFreshnessPolicy.TRIAL_MERGE_VERIFY
                        drift_verify_step = self.store.add_step(
                            TimelineStep(
                                id=_step_id(),
                                run_id=run.id,
                                round_num=step_round,
                                kind=StepKind.VERIFY,
                                status=StepStatus.RUNNING,
                                summary=(
                                    f"Re-verifying via trial-merge with updated "
                                    f"{spec.target_branch!r} ({current_target_sha[:8]}): "
                                    f"{converge_verify_cmd}"
                                ),
                            )
                        )
                        trial_res = self.sandbox.run_verify_with_trial_merge(
                            worktree_path,
                            spec.target_branch,
                            converge_verify_cmd,
                        )
                        trial_failure_log = (
                            _format_local_verify_failure(trial_res)
                            if not trial_res.succeeded
                            else ""
                        )
                        self.store.update_step(
                            drift_verify_step.model_copy(
                                update={
                                    "status": (
                                        StepStatus.PASSED
                                        if trial_res.succeeded
                                        else StepStatus.FAILED
                                    ),
                                    "summary": (
                                        f"Trial-merge verification passed against "
                                        f"{spec.target_branch!r} ({current_target_sha[:8]})"
                                        if trial_res.succeeded
                                        else f"Trial-merge verification failed against "
                                        f"{spec.target_branch!r} ({current_target_sha[:8]}, "
                                        f"exit={trial_res.exit_code})"
                                    ),
                                    "duration_ms": trial_res.duration_ms,
                                    "output_excerpt": _excerpt(
                                        trial_failure_log
                                        if not trial_res.succeeded
                                        else trial_res.combined_output
                                    ),
                                    "finished_at": utc_now_iso(),
                                }
                            )
                        )
                        run = self.store.update_run(
                            run.model_copy(
                                update={"verify_ms": run.verify_ms + trial_res.duration_ms}
                            )
                        )
                        self.store.append_event(
                            "run.merge_reverified",
                            (
                                f"Trial-merge verification "
                                f"{'passed' if trial_res.succeeded else 'failed'} for {spec.id} "
                                f"against {spec.target_branch!r} ({current_target_sha[:8]})."
                            ),
                            spec_id=spec.id,
                            run_id=run.id,
                            payload={
                                "target_branch": spec.target_branch,
                                "target_sha": current_target_sha,
                                "passed": trial_res.succeeded,
                            },
                        )
                        if trial_res.succeeded:
                            return self._complete_merge(spec, run, refreshed_pr)
                        drift_verify_failure = trial_failure_log

            # Merge lock released before pausing or running drift Auto-Fix
            if drift_conflict_reason is not None:
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=drift_conflict_reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=_excerpt(drift_conflict_reason),
                )

            assert drift_verify_failure is not None
            verify_fingerprint = _normalize_verify_failure_fingerprint(drift_verify_failure)
            if (
                verify_fingerprint
                and last_verify_failure_fingerprint is not None
                and verify_fingerprint == last_verify_failure_fingerprint
            ):
                reason = (
                    "Verify stagnation guard tripped: identical trial-merge verification "
                    f"failure repeated across consecutive rounds (round {step_round}, "
                    f"fingerprint={verify_fingerprint[:12]})."
                )
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=_excerpt(drift_verify_failure),
                )
            last_verify_failure_fingerprint = verify_fingerprint or None

            budget_round = step_round if _existing_run is not None else converge_round
            if budget_round >= self.config.max_autofix_rounds:
                reason = (
                    f"Circuit breaker tripped: trial-merge verification against updated "
                    f"{spec.target_branch!r} failed after {budget_round} autofix round(s) "
                    f"({converge_verify_cmd})."
                )
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=_excerpt(drift_verify_failure),
                )

            if stop_event is not None and stop_event.is_set():
                shutdown_reason = (
                    f"Graceful shutdown requested before starting drift Auto-Fix round "
                    f"{step_round + 1} for {spec.id}."
                )
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=shutdown_reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=_excerpt(drift_verify_failure or shutdown_reason),
                )

            sync_ok, new_base_sha, new_head_sha = self.sandbox.merge_target_into_worktree(
                worktree_path, spec.target_branch
            )
            if not sync_ok:
                sync_reason = (
                    f"Failed to merge updated {spec.target_branch!r} into worktree "
                    f"for {spec.id} before drift Auto-Fix."
                )
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=sync_reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=_excerpt(drift_verify_failure),
                )

            # Advance BOTH base_sha and prev_head_sha so sibling edits never pollute
            # path boundary checks or Round >= 1 frozen-delta review.
            # Keep persisted `run.head_sha` aligned with the live PR / origin ref until
            # `ensure_pull_request` pushes the Auto-Fix commit so pausing at NEEDS_HUMAN
            # never triggers a false `live_sha != latest.head_sha` auto-resume loop.
            base_sha = new_base_sha
            head_sha = new_head_sha
            prev_head_sha = new_head_sha
            tracked_head_sha = (
                self._resolve_live_pr_head_sha(branch_name, refreshed_pr) or run.head_sha
            )
            run = self.store.update_run(
                run.model_copy(
                    update={
                        "base_sha": base_sha,
                        "head_sha": tracked_head_sha,
                    }
                )
            )

            converge_round += 1
            step_round += 1
            before_drift_autofix_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
            run, ok = self._execute_autofix_round(
                spec=spec,
                run=run,
                worktree_path=worktree_path,
                base_sha=base_sha,
                round_num=step_round,
                active_lessons=resolved_lessons,
                prior_findings=[],
                verify_failure_output=drift_verify_failure,
                original_spec_raw=original_spec_raw,
                runner=self.converge_runner,
                session_ref=run.coding_session_ref,
                handoff_stage=handoff_stage,
                stop_event=stop_event,
            )
            if not ok:
                return run
            after_drift_autofix_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
            if after_drift_autofix_snapshot == before_drift_autofix_snapshot:
                reason = (
                    f"Verify stagnation guard tripped: Auto-Fix round {converge_round} made "
                    f"zero worktree changes after trial-merge verification failure "
                    f"({converge_verify_cmd})."
                )
                return self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=_excerpt(drift_verify_failure),
                )
            continue

    # ------------------------------------------------------------------
    # Single-Spec Full Execution (Dispatch -> Converge)
    # ------------------------------------------------------------------

    def execute_spec(
        self,
        spec: SpecContract,
        *,
        worker_role: WorkerRole | str | None = None,
        claimed_run: RunRecord | None = None,
        active_lessons: list[Lesson] | None = None,
        stop_event: threading.Event | None = None,
    ) -> RunRecord:
        """Execute full Dispatch -> Converge lifecycle for `spec` (single-host or solo mode)."""
        if spec.is_promotion:
            return self.execute_promotion(
                spec,
                claimed_run=claimed_run,
                stop_event=stop_event,
            )

        effective_role = _normalize_worker_role(worker_role, self.config.worker_role)
        outcome = self._dispatch_spec_internal(
            spec,
            run_stage=RunStage.FULL,
            keep_worktree_on_success=True,
            claimed_run=claimed_run,
            active_lessons=active_lessons,
            stop_event=stop_event,
        )
        if outcome.envelope is None:
            return outcome.run

        return self.converge_spec(
            spec,
            handoff=outcome.envelope,
            pr=outcome.pr,
            worker_role=effective_role,
            active_lessons=active_lessons,
            stop_event=stop_event,
            _existing_run=outcome.run,
            _existing_worktree=outcome.worktree_path,
            _existing_base_sha=outcome.base_sha,
            _existing_reviewed_head_sha=outcome.reviewed_head_sha,
        )

    # ------------------------------------------------------------------
    # Promotion Spec Execution State Machine (Converge-Only)
    # ------------------------------------------------------------------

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
        if latest is not None and (
            latest.phase == RunPhase.NEEDS_HUMAN
            or (latest.stage == RunStage.DISPATCH and latest.finished_at is not None)
        ):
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
        if self._handoff_enabled():
            assert self.handoff_channel is not None
            with contextlib.suppress(HandoffError):
                self.handoff_channel.clear_envelope(self._channel_project_id(), spec.id)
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
        if self._handoff_enabled():
            assert self.handoff_channel is not None
            with contextlib.suppress(HandoffError):
                self.handoff_channel.clear_envelope(self._channel_project_id(), spec.id)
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
    # Internal Stage Profile, Git Remote & Sandbox Hook Helpers
    # ------------------------------------------------------------------

    def _resolve_verify_cmd(self, spec: SpecContract, *, stage: str) -> str:
        if spec.verify_cmd:
            return spec.verify_cmd
        if stage == "converge":
            return self.config.converge_verify_cmd or self.config.default_verify_cmd
        return self.config.dispatch_verify_cmd or self.config.default_verify_cmd

    def _resolve_verify_profile(self, spec: SpecContract, *, stage: str) -> str:
        return self._resolve_verify_cmd(spec, stage=stage)

    def _resolve_review_profile(self, *, stage: str) -> str:
        if stage == "converge":
            runner_kind = (self.config.converge_runner or self.config.runner).value
            model_name = (
                self.config.converge_antigravity_model or self.config.antigravity_model or "default"
            )
        else:
            runner_kind = self.config.runner.value
            model_name = self.config.antigravity_model or "default"
        policy = self.config.review_policy
        return (
            f"{runner_kind}:{model_name}:{policy.scope_policy.value}:"
            f"{policy.skeptic_verifier_mode}:{policy.poc_gate_mode.value}"
        )

    @staticmethod
    def _render_pr_body(
        spec: SpecContract,
        metadata: PullRequestMetadata,
        *,
        brief: EvidenceBrief | None = None,
        diff_stats: list[FileDiffStat] | None = None,
    ) -> str:
        sections = [
            f"Autonomous Pull Request for **{spec.id}** (`{spec.kind.value}`).",
            f"Target branch: `{spec.target_branch}`",
        ]
        if brief is not None:
            brief_md = render_evidence_brief_markdown(brief, diff_stats)
            if brief_md:
                sections.append(brief_md)
        sections.append(render_pr_metadata_comment(metadata))
        return "\n\n".join(sections)

    def _run_target_git(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [self._git_bin, "-c", "core.hooksPath=/dev/null", *args]
        proc = subprocess.run(
            cmd,
            cwd=cwd or self.repo_root,
            env=_git_subprocess_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        if check and proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise WorkspaceError(f"Target Git command failed ({' '.join(args[:3])}): {detail}")
        return proc

    def _has_target_origin(self) -> bool:
        proc = self._run_target_git(["remote", "get-url", "origin"], check=False)
        return proc.returncode == 0 and bool(proc.stdout.strip())

    def _fetch_target_origin(self) -> None:
        if not self._has_target_origin():
            return
        with self.repo_locks.git_admin():
            self._run_target_git(["fetch", "origin", "--prune"], check=False)

    def _sync_local_target_branch_from_origin(self, target_branch: str) -> None:
        """Keep local `refs/heads/<target_branch>` aligned with `origin/<target_branch>`."""
        if not self._has_target_origin():
            return
        with self.repo_locks.git_admin():
            remote_ref = f"refs/remotes/origin/{target_branch}"
            remote_proc = self._run_target_git(["rev-parse", "--verify", remote_ref], check=False)
            if remote_proc.returncode != 0 or not remote_proc.stdout.strip():
                return
            remote_sha = remote_proc.stdout.strip()

            local_ref = f"refs/heads/{target_branch}"
            local_proc = self._run_target_git(["rev-parse", "--verify", local_ref], check=False)
            if local_proc.returncode == 0 and local_proc.stdout.strip() == remote_sha:
                return

            head_branch_proc = self._run_target_git(
                ["symbolic-ref", "--short", "HEAD"], check=False
            )
            checked_out = (
                head_branch_proc.stdout.strip() if head_branch_proc.returncode == 0 else None
            )
            if checked_out == target_branch:
                status_proc = self._run_target_git(["status", "--porcelain"], check=False)
                if status_proc.returncode == 0 and not status_proc.stdout.strip():
                    self._run_target_git(["merge", "--ff-only", remote_ref], check=False)
            else:
                self._run_target_git(["update-ref", local_ref, remote_sha], check=False)

    def _push_target_branch_to_origin(
        self,
        cwd: Path,
        branch_name: str,
        *,
        force: bool = False,
    ) -> None:
        if not self._has_target_origin():
            return
        args = ["push"]
        if force:
            args.append("--force")
        args.extend(["origin", f"refs/heads/{branch_name}:refs/heads/{branch_name}"])
        self._run_target_git(args, cwd=cwd, check=True)

    def _resolve_live_pr_head_sha(self, branch_name: str, pr: PullRequestInfo) -> str | None:
        """Return live branch HEAD SHA (detecting manual pushes on remote/local refs)."""
        live_sha = pr.head_sha.strip() if pr.head_sha else ""
        if isinstance(self.host, LocalGitAdapter):
            for ref in (f"refs/remotes/origin/{branch_name}", f"refs/heads/{branch_name}"):
                proc = self._run_target_git(["rev-parse", "--verify", ref], check=False)
                if proc.returncode == 0 and proc.stdout.strip():
                    return proc.stdout.strip()
        return live_sha or None

    def _safe_get_worktree_metadata(self, worktree_path: Path) -> dict[str, str]:
        getter = getattr(self.sandbox, "get_worktree_metadata", None)
        if not callable(getter):
            return {}
        try:
            meta = getter(worktree_path)
        except Exception:
            return {}
        return dict(meta) if isinstance(meta, dict) else {}

    def _safe_report_worktree_status(
        self,
        worktree_path: Path | str | None,
        *,
        status: str,
        comment: str = "",
        needs_attention: bool = False,
    ) -> None:
        if not worktree_path:
            return
        reporter = getattr(self.sandbox, "report_worktree_status", None)
        if not callable(reporter):
            return
        try:
            reporter(
                Path(worktree_path),
                status=status,
                comment=comment,
                needs_attention=needs_attention,
            )
        except Exception:
            return

    def _safe_attach_worktree_reference(
        self,
        worktree_path: Path | str | None,
        *,
        url: str | None,
        kind: str = "pull_request",
    ) -> None:
        if not worktree_path or not url:
            return
        attacher = getattr(self.sandbox, "attach_worktree_reference", None)
        if not callable(attacher):
            return
        try:
            attacher(Path(worktree_path), url=url, kind=kind)
        except Exception:
            return

    def _publish_handoff_state(
        self,
        *,
        spec: SpecContract,
        run: RunRecord,
        stage: HandoffStage,
        state: HandoffState,
        gate: NeedsHumanGate | None = None,
        reason: str = "",
        error_excerpt: str = "",
    ) -> None:
        if not self._handoff_enabled():
            return
        assert self.handoff_channel is not None
        envelope = HandoffEnvelope(
            project_id=self.project_id,
            spec_id=spec.id,
            spec_sha=compute_spec_sha(spec),
            owner=spec.owner,
            executor_host=self.config.resolved_host_id(),
            stage=stage,
            state=state,
            gate=gate,
            reason=reason,
            error_excerpt=error_excerpt,
            branch_name=run.branch_name,
            pr_number=run.pr_number,
            pr_url=run.pr_url,
            head_sha=run.head_sha,
            dispatch_rounds=run.autofix_round,
            coding_ms=run.coding_ms + run.autofix_ms,
            local_review_ms=run.review_ms,
            lessons_used=list(run.lessons_used),
            ade_provider=run.ade_provider,
            ade_workspace_ref=run.ade_workspace_ref,
            ade_session_ref=run.coding_session_ref,
        )
        self.handoff_channel.publish_envelope(envelope)

    def _finalize_archived_spec(self, spec_id: str) -> None:
        """Clear `fc/state` envelope and push archived Spec commit when enabled."""
        if self._handoff_enabled():
            assert self.handoff_channel is not None
            with contextlib.suppress(HandoffError):
                self.handoff_channel.clear_envelope(self._channel_project_id(), spec_id)
        if self.control_plane_syncer is not None:
            with contextlib.suppress(HandoffError):
                self.control_plane_syncer.commit_and_push_archive(
                    spec_id,
                    specs_root=self.spec_store.specs_root,
                )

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
        self,
        spec: SpecContract,
        merged_members: list[SpecContract],
        *,
        brief: EvidenceBrief | None = None,
        diff_stats: list[FileDiffStat] | None = None,
    ) -> str:
        header = (
            f"Consolidated Promotion Pull Request for **{spec.id}**: "
            f"`{spec.promote_from}` -> `{spec.target_branch}`."
        )
        if not merged_members:
            base = (
                f"{header}\n\n"
                f"_No merged member Specs recorded; promoting commits directly from "
                f"`{spec.promote_from}`._"
            )
            if brief is not None:
                brief_md = render_evidence_brief_markdown(brief, diff_stats)
                if brief_md:
                    return f"{base}\n\n{brief_md}"
            return base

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
        body = "\n".join(lines)
        if brief is not None:
            brief_md = render_evidence_brief_markdown(brief, diff_stats)
            if brief_md:
                return f"{body}\n\n{brief_md}"
        return body

    def _resolve_merge_strategy(self, spec: SpecContract) -> MergeStrategy:
        if spec.merge_strategy is not None:
            return spec.merge_strategy
        if spec.is_promotion:
            return self.config.default_promotion_merge_strategy
        return self.config.default_merge_strategy

    def _enforce_spec_immutability(self, spec: SpecContract, original_raw: str) -> bool:
        with self.spec_store.locked():
            spec_path = self.spec_store.resolve_spec_path(spec)
            if not spec_path.is_file():
                return False
            current = self.spec_store.get_spec(spec.id)
            if (
                current.allowed_paths != spec.allowed_paths
                or current.authorized_protected_paths != spec.authorized_protected_paths
            ):
                self.spec_store.restore_spec_raw(spec, original_raw)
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

    def _persist_run_evidence(
        self,
        spec: SpecContract,
        run: RunRecord,
        *,
        diff_stats: list[FileDiffStat] | None = None,
    ) -> EvidenceBrief:
        resolved_stats = diff_stats
        if resolved_stats is None:
            existing = self.store.get_run_detail(run.id)
            resolved_stats = list(existing.diff_stats) if existing is not None else []
        steps = self.store.list_steps(run.id)
        findings = self.store.list_findings(run.id)
        brief = build_evidence_brief(
            spec=spec,
            run=run,
            steps=steps,
            findings=findings,
            diff_stats=resolved_stats,
            protected_paths=self.config.protected_paths,
        )
        self.store.save_run_evidence(
            run.id,
            diff_stats=resolved_stats if diff_stats is not None else None,
            evidence_brief=brief,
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
