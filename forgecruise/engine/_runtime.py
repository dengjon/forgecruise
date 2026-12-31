"""Shared `EngineRuntime` providing host, profile, step, handoff, ADE, and pause helpers."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from forgecruise.engine.research_lane import ResearchLaneCoordinator

from forgecruise.config import (
    SQUASH_FF_ONLY_ERROR,
    HandoffMode,
    ProjectConfig,
    RunnerKind,
    SandboxKind,
    VerifyExecutorMode,
    VerifyProfileRule,
    compute_boundary_policy_digest,
    validate_branch_policy_for_spec,
)
from forgecruise.council import (
    BoundCouncilTarget,
    CouncilExecutionPlan,
    ResolvedCouncilMember,
    _extract_runner_executable,
    infer_runner_kind,
    resolve_council_execution_plan,
)
from forgecruise.engine._git_ops import TargetGitOps
from forgecruise.engine._helpers import (
    DEFAULT_CLAIM_STALE_AFTER_SEC,
    LessonProvider,
    ResolvedVerifyPlan,
    RunnerStage,
    VerifyProfileError,
    _excerpt,
    _step_id,
    build_handoff_envelope,
    build_verify_context,
    call_with_optional_stop_event,
    fetch_remote_ci_log,
    format_commit_status_description,
    format_spike_pause,
    is_pr_ready_to_merge,
    pr_approval_policy_error,
    requires_human_approval,
    resolve_coding_model_effort,
    resolve_effective_runner_identity,
    resolve_merge_strategy,
    resolve_review_model_effort,
    resolve_review_profile,
    resolve_stage_runner_config,
    resolve_verify_plan,
    run_verify_commands_supervised,
    run_worktree_verify,
    safe_attach_worktree_reference,
    safe_get_pull_request,
    safe_get_worktree_metadata,
    safe_post_comment,
    safe_report_worktree_status,
)
from forgecruise.handoff import (
    _UNSET,
    ArchiveVersionMismatchError,
    ControlPlaneSyncer,
    GitStateChannel,
    HandoffError,
)
from forgecruise.models import (
    BaseSyncStrategy,
    BoundaryApprovalGrant,
    BoundaryNonWaivableReason,
    CheckStatus,
    CommandExecutionResult,
    ControlIntentKind,
    EffectiveRunnerIdentity,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    MergeStrategy,
    NeedsHumanGate,
    PathBoundaryCheck,
    PullRequestInfo,
    ReasoningEffort,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecKind,
    SpecStatus,
    StepKind,
    StepOutcomeCode,
    StepStatus,
    TimelineStep,
    compute_spec_sha,
    utc_now_iso,
)
from forgecruise.ports import AgentRunner, GitHostAdapter, WorkspaceSandbox, WorktreeObserver
from forgecruise.projections import _sanitize_cli_project_flag, parse_iso_utc, redact_text
from forgecruise.review import ReviewOrchestrator
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.verify_executors import (
    VerifyExecutor,
    config_allows_cross_host_reuse,
    config_allows_same_host_reuse,
    verify_executor_config_fingerprint,
)
from forgecruise.workspace import (
    GitRepoLocks,
    VerifyContext,
    WorkspaceError,
    classify_merge_tree_write_result,
    resolve_verify_passthrough_env,
)

_CLAIM_RENEW_INTERVAL_SEC = DEFAULT_CLAIM_STALE_AFTER_SEC / 4
PENDING_VERIFY_PROFILE_ERROR = (
    "Verification profile escalation pending; retry after re-verification"
)
_FULL_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MergeTrial:
    """The exact commit audited for a target/source pair, independent of mutable refs."""

    target_sha: str
    head_sha: str
    checkout_sha: str
    envelope_digest: str


@dataclass(frozen=True)
class MergeConflictInfo:
    """Structured verified Git merge conflict sampled from a pinned merge-tree probe."""

    target_branch: str
    target_sha: str
    head_sha: str
    conflict_files: tuple[str, ...]
    reason: str
    eval_spec: SpecContract | None = None


class EngineRuntime:
    """Shared execution context providing safe Git, host, handoff, ADE, and SQLite helpers."""

    def __init__(
        self,
        *,
        repo_root: Path,
        config: ProjectConfig,
        spec_store: FilesystemSpecStore,
        store: RuntimeStore,
        sandbox: WorkspaceSandbox,
        runner: AgentRunner,
        review_runner: AgentRunner,
        converge_runner: AgentRunner,
        converge_review_runner: AgentRunner,
        skeptic_verifier_runner: AgentRunner | None,
        review_orchestrator: ReviewOrchestrator,
        host: GitHostAdapter,
        lesson_provider: LessonProvider,
        handoff_channel: GitStateChannel | None,
        control_plane_syncer: ControlPlaneSyncer | None,
        project_id: str,
        cli_flag: str,
        repo_locks: GitRepoLocks,
        agent_call_semaphore: threading.Semaphore | None,
        worktree_observer: WorktreeObserver | None = None,
        council_member_runners: Sequence[AgentRunner] | None = None,
    ) -> None:
        from forgecruise.ade.orca import OrcaAgentRunner
        from forgecruise.runners.antigravity import AntigravityRunner
        from forgecruise.runners.codex import CodexRunner

        # Direct Orca engines synthesize a headless reviewer before runtime binding.
        if (
            isinstance(runner, OrcaAgentRunner)
            and isinstance(review_runner, (AntigravityRunner, CodexRunner))
            and not review_runner.agent_idle_timeout_explicit
        ):
            review_runner.agent_idle_timeout_sec = config.agent_idle_timeout_sec

        self.repo_root, self.config = repo_root, config
        self.spec_store, self.store, self.sandbox = spec_store, store, sandbox
        self.worktree_observer = worktree_observer
        self.runner, self.review_runner = runner, review_runner
        self.converge_runner, self.converge_review_runner = converge_runner, converge_review_runner
        self.skeptic_verifier_runner = skeptic_verifier_runner
        self.council_member_runners: tuple[AgentRunner, ...] = tuple(council_member_runners or ())
        self.review_orchestrator, self.host = review_orchestrator, host
        self.lesson_provider = lesson_provider
        self.handoff_channel, self.control_plane_syncer = handoff_channel, control_plane_syncer
        self.project_id, self.cli_flag = project_id, cli_flag
        spec_store.research_managed_ids = lambda: store.list_research_managed_spec_ids(
            project_id=project_id
        )
        self.repo_locks, self.agent_call_semaphore = repo_locks, agent_call_semaphore
        self._commit_status_lock = threading.Lock()
        self._last_verified_profile_lock = threading.Lock()
        self._last_verified_profile_by_run: dict[str, tuple[str, str]] = {}
        self._claim_stops: dict[str, threading.Event] = {}
        self._claim_lock = threading.Lock()
        self.research_lane: ResearchLaneCoordinator | None = None
        self.git_ops = TargetGitOps(
            repo_root=repo_root, sandbox=sandbox, host=host, repo_locks=repo_locks
        )

    def is_research_managed(self, spec_id: str, spec: SpecContract | None = None) -> bool:
        """Return True iff `spec` has a research contract OR durable `research_attempts`."""
        if spec is not None and spec.research is not None:
            return True
        return self.store.has_research_attempts(spec_id, project_id=self.project_id) is True

    def require_delivery_spec(self, spec: SpecContract) -> None:
        """Reject research at delivery entry points before any side effects."""
        if self.is_research_managed(spec.id, spec):
            raise ValueError(f"Refusing delivery operation for research-managed Spec {spec.id}.")

    def sync_specs(self) -> list[SpecContract]:
        with self.spec_store.locked():
            specs = self.spec_store.list_specs(include_archived=True)
            self.store.sync_specs(specs)
            return specs

    def sync_control_plane(self) -> None:
        if self.control_plane_syncer is not None:
            self.control_plane_syncer.sync_specs_branch()
        if self.handoff_enabled():
            assert self.handoff_channel is not None
            self.handoff_channel.pull()

    def handoff_enabled(self) -> bool:
        return (
            self.config.handoff_mode == HandoffMode.GIT_STATE and self.handoff_channel is not None
        )

    def _renew_active_claim(self, run: RunRecord, stopped: threading.Event) -> bool:
        """Refresh only the live execution. Normal publish elides timestamp-only changes."""
        channel = self.handoff_channel
        assert channel is not None

        def renew(
            current: HandoffEnvelope | None,
            oid: str | None,
            execution_id: str | None,
            initial_oid: str | None,
            retry: bool,
        ) -> tuple[Literal["write", "noop"], HandoffEnvelope | None, str, str | None]:
            if (
                stopped.is_set()
                or current is None
                or current.state not in {HandoffState.RUNNING, HandoffState.CONVERGING}
                or current.executor_host != run.executor_host
                or current.branch_name != run.branch_name
                or execution_id not in {None, run.id}
                or (retry and oid != initial_oid)
            ):
                return "noop", None, "", None
            refreshed = current.model_copy(update={"updated_at": utc_now_iso()})
            return "write", refreshed, f"fc(state): renew {run.spec_id}", execution_id

        return (
            channel._cas_update_envelope(
                rel_path=channel.envelope_rel_path(self.channel_project_id(), run.spec_id),
                op_label="renew",
                spec_id=run.spec_id,
                evaluate=renew,
            )
            is not None
        )

    def ensure_claim_heartbeat(self, run_id: str) -> None:
        """Keep one renewal loop across steps and unrecorded work such as advisory review."""
        if not self.handoff_enabled():
            return
        with self._claim_lock:
            if run_id in self._claim_stops:
                return
            stopped = self._claim_stops[run_id] = threading.Event()
        worker = threading.current_thread()

        def monitor() -> None:
            try:
                while not stopped.wait(_CLAIM_RENEW_INTERVAL_SEC) and worker.is_alive():
                    run = self.store.get_run(run_id)
                    if run is None or not run.phase.is_transient:
                        return
                    try:
                        if not self._renew_active_claim(run, stopped):
                            return
                    except (HandoffError, OSError):
                        logging.getLogger(__name__).exception(
                            "Cannot renew fc/state claim for %s", run.id
                        )
            finally:
                with self._claim_lock:
                    if self._claim_stops.get(run_id) is stopped:
                        del self._claim_stops[run_id]

        threading.Thread(target=monitor, name=f"claim-{run_id}", daemon=True).start()

    def _stop_claim_heartbeat(self, run_id: str) -> None:
        with self._claim_lock:
            if stopped := self._claim_stops.pop(run_id, None):
                stopped.set()

    def channel_project_id(self) -> str | None:
        if self.handoff_channel is not None and self.handoff_channel.single_repo:
            return None
        return self.project_id

    def read_handoff_envelopes(self, *, pull_first: bool = False) -> dict[str, HandoffEnvelope]:
        if not self.handoff_enabled():
            return {}
        assert self.handoff_channel is not None
        try:
            if self.store.read_only:
                return {
                    item.spec_id.upper(): item
                    for item in self.handoff_channel.read_envelopes_snapshot(
                        project_id=self.channel_project_id()
                    )
                }
            envs = self.handoff_channel.list_envelopes(
                project_id=self.channel_project_id(), pull_first=pull_first
            )
        except HandoffError:
            return {}
        return {item.spec_id.upper(): item for item in envs}

    @staticmethod
    def are_dependencies_merged(spec: SpecContract, specs_by_id: dict[str, SpecContract]) -> bool:
        return all(
            dep in specs_by_id and specs_by_id[dep].status == SpecStatus.MERGED
            for dep in spec.depends_on
        )

    def run_target_git(
        self, args: list[str], *, cwd: Path | None = None, check: bool = False
    ) -> subprocess.CompletedProcess[str]:
        return self.git_ops.run_git(args, cwd=cwd, check=check)

    def has_target_origin(self) -> bool:
        return self.git_ops.has_origin()

    def fetch_target_origin(self) -> None:
        self.git_ops.fetch_origin()

    def sync_local_target_branch_from_origin(self, target_branch: str) -> None:
        self.git_ops.sync_local_target_branch_from_origin(target_branch)

    def push_target_branch_to_origin(
        self, cwd: Path, branch_name: str, *, force: bool = False
    ) -> None:
        self.git_ops.push_branch_to_origin(cwd, branch_name, force=force)

    def resolve_target_branch_sha(self, target_branch: str) -> str:
        return self.git_ops.resolve_target_branch_sha(target_branch)

    def resolve_verify_target_sha(self, target_branch: str) -> str | None:
        """Match landing's ref precedence without invoking the merge-time sandbox hook."""
        from forgecruise.hosts.local import LocalGitAdapter

        cleaned = target_branch.strip()
        if not cleaned or cleaned.startswith("-"):
            return None
        refs = (f"refs/remotes/origin/{cleaned}", f"refs/heads/{cleaned}")
        if isinstance(self.host, LocalGitAdapter):
            refs = refs[::-1]
        for ref in refs:
            proc = self.run_target_git(
                ["rev-parse", "--verify", f"{ref}^{{commit}}"],
                check=False,
            )
            if proc.returncode == 0:
                oid = proc.stdout.strip()
                if _FULL_HEX_SHA_RE.fullmatch(oid):
                    return oid.lower()
        return None

    def resolve_live_pr_head_sha(self, branch_name: str, pr: PullRequestInfo) -> str | None:
        return self.git_ops.resolve_live_pr_head_sha(branch_name, pr)

    def safe_get_pull_request(
        self,
        *,
        branch_name: str,
        pr_number: int | None = None,
        spec_id: str | None = None,
        run_id: str | None = None,
        observe_only: bool = False,
    ) -> PullRequestInfo | None:
        # The queued approval worker fetches the live PR before calling run_approve_pr.
        # Polling and recovery must still observe external merges on blocked Specs.
        if not observe_only and spec_id and run_id and pr_number is not None:
            run = self.store.get_run(run_id)
            # An interrupted MERGING run can still carry its previous approval gate.
            if (
                run
                and run.phase == RunPhase.NEEDS_HUMAN
                and run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
            ):
                spec = self.spec_store.get_spec(spec_id)
                if reason := self.pr_approval_policy_error(spec):
                    from forgecruise.scheduler import _ApprovePrPrecheckError

                    raise _ApprovePrPrecheckError(reason)
        return safe_get_pull_request(
            self.host,
            self.store,
            branch_name=branch_name,
            pr_number=pr_number,
            spec_id=spec_id,
            run_id=run_id,
        )

    def safe_post_comment(
        self, *, pr_number: int, body: str, spec_id: str | None = None, run_id: str | None = None
    ) -> None:
        safe_post_comment(
            self.host, self.store, pr_number=pr_number, body=body, spec_id=spec_id, run_id=run_id
        )

    def safe_publish_commit_status(
        self,
        head_sha: str | None,
        state: str,
        *,
        description: str = "",
        target_branch: str | None = None,
        target_sha: str | None = None,
        profile_name: str | None = None,
        spec_id: str | None = None,
        run_id: str | None = None,
        target_url: str | None = None,
    ) -> bool:
        """Publish an opt-in, non-fatal commit status guarded by a per-runtime lock."""
        if not self.config.publish_commit_status:
            return False
        clean_sha = (head_sha or "").strip()
        if not clean_sha:
            return False
        clean_state = state.strip().lower()
        if not clean_state:
            return False
        if (
            clean_state in {"pending", "running", "inprogress"}
            and not self.config.publish_pending_commit_status
        ):
            return False
        setter = getattr(self.host, "set_commit_status", None)
        if not callable(setter):
            return False
        context = self.config.commit_status_context
        formatted_description = format_commit_status_description(
            target_branch=target_branch,
            target_sha=target_sha,
            profile_name=profile_name,
            detail=description,
        )
        with self._commit_status_lock:
            try:
                setter(
                    clean_sha,
                    clean_state,
                    context,
                    description=formatted_description,
                    target_url=target_url,
                )
                return True
            except Exception as exc:
                redacted_err = redact_text(str(exc))
                _logger.warning(
                    "Non-fatal error publishing commit status %s=%s for %s: %s",
                    context,
                    clean_state,
                    clean_sha[:12],
                    redacted_err,
                )
                with contextlib.suppress(Exception):
                    self.store.append_event(
                        "run.commit_status_failed",
                        f"Non-fatal error publishing commit status ({context}={clean_state}) "
                        f"for {clean_sha[:12]}: {redacted_err}",
                        spec_id=spec_id,
                        run_id=run_id,
                        payload={
                            "head_sha": clean_sha,
                            "state": clean_state,
                            "context": context,
                            "error": redacted_err,
                        },
                    )
                return False

    def fetch_remote_ci_log(self, pr: PullRequestInfo, *, fallback_head_sha: str) -> str:
        return fetch_remote_ci_log(self.host, pr, fallback_head_sha=fallback_head_sha)

    def is_pr_ready_to_merge(self, target_branch: str, pr: PullRequestInfo) -> bool:
        return is_pr_ready_to_merge(self.config, target_branch, pr)

    def requires_human_approval(self, target_branch: str) -> bool:
        return requires_human_approval(self.config, target_branch)

    @staticmethod
    def conversion_approval_key(
        spec: SpecContract, run: RunRecord, env: HandoffEnvelope | None
    ) -> str | None:
        """Bind a portable CLI approval to the exact paused contract, PR and head."""
        if (
            not spec.converted_from_spike_sha
            or not run.head_sha
            or not run.pr_number
            or env is None
            or env.state != HandoffState.NEEDS_HUMAN
            or env.gate != NeedsHumanGate.AWAITING_PR_APPROVAL
            or env.spec_id != spec.id
            or env.spec_sha != compute_spec_sha(spec)
            or env.pr_number != run.pr_number
            or env.head_sha != run.head_sha
            or env.branch_name != run.branch_name
        ):
            return None
        return f"{env.spec_sha}:{run.pr_number}:{run.head_sha}"

    def has_stale_spike_approval(
        self,
        spec: SpecContract,
        run: RunRecord,
        pr: PullRequestInfo | None = None,
    ) -> bool:
        """Require fresh approval of the current PR and head after SPIKE conversion."""
        if not self.requires_human_approval(spec.target_branch) or not run.head_sha:
            return False
        number = pr.number if pr is not None else run.pr_number
        if spec.converted_from_spike_sha and pr:
            if not pr.approved or pr.head_sha != run.head_sha or number != run.pr_number:
                return True
            converted_at = parse_iso_utc(spec.spike_converted_at)
            if converted_at and pr.approval_time_floor and pr.approval_time_floor > converted_at:
                return False
            from forgecruise.hosts.local import LocalGitAdapter

            if not isinstance(self.host, LocalGitAdapter):
                return True
            if self.handoff_enabled():
                env = self.read_handoff_envelopes(pull_first=True).get(spec.id)
                if (
                    env
                    and env.conversion_approval
                    and env.conversion_approval == self.conversion_approval_key(spec, run, env)
                ):
                    return False
        events = self.store.list_events_by_types(["spec.converted", "pr.approved"])
        matching_local_approval = False
        for event in reversed(events):
            if event.spec_id != spec.id:
                continue
            if event.event_type == "spec.converted":
                if spec.converted_from_spike_sha:
                    return not (
                        matching_local_approval
                        and event.payload.get("old_spec_sha") == spec.converted_from_spike_sha
                    )
                # Hosts can retain reviews across pushes to the same PR.
                return event.payload.get("invalidated_head_sha") == run.head_sha or (
                    number is not None and event.payload.get("invalidated_pr_number") == number
                )
            if (
                event.event_type == "pr.approved"
                and number is not None
                and event.payload.get("pr_number") == number
                and event.payload.get("head_sha") == run.head_sha
            ):
                if event.payload.get("converted_from_spike_sha") == spec.converted_from_spike_sha:
                    return False
                matching_local_approval = True
        # The converting host may be the only one with a spec.converted event.
        return bool(spec.converted_from_spike_sha)

    def resolve_merge_strategy(self, spec: SpecContract) -> MergeStrategy:
        return resolve_merge_strategy(self.config, spec)

    def merge_strategy_error(self, strategy: MergeStrategy) -> str | None:
        if strategy != MergeStrategy.SQUASH_FF_ONLY:
            return None
        from forgecruise.hosts.bitbucket import BitbucketAdapter, BitbucketServerAdapter

        if isinstance(self.host, BitbucketServerAdapter) or (
            isinstance(self.host, BitbucketAdapter) and self.host.flavor == "server"
        ):
            return None
        return SQUASH_FF_ONLY_ERROR

    def branch_policy_error(self, spec: SpecContract) -> str | None:
        return validate_branch_policy_for_spec(self.config, spec) or self.merge_strategy_error(
            self.resolve_merge_strategy(spec)
        )

    def pr_approval_policy_error(self, spec: SpecContract) -> str | None:
        return pr_approval_policy_error(
            self.config, spec, self.cli_flag
        ) or self.merge_strategy_error(self.resolve_merge_strategy(spec))

    def get_forced_verify_profile(self, spec_id: str) -> str | None:
        return self.store.get_spec_controls(spec_id).forced_verify_profile

    def record_last_verified_profile(
        self, run_id: str, head_sha: str, verify_profile_digest: str
    ) -> None:
        with self._last_verified_profile_lock:
            self._last_verified_profile_by_run[run_id] = (head_sha, verify_profile_digest)

    def get_last_verified_profile(self, run_id: str) -> tuple[str, str] | None:
        with self._last_verified_profile_lock:
            return self._last_verified_profile_by_run.get(run_id)

    def resolve_verify_plan(
        self,
        spec: SpecContract,
        *,
        stage: str,
        forced_verify_profile: str | None = _UNSET,
        cli_cmd: str | None = None,
    ) -> ResolvedVerifyPlan:
        forced = (
            self.get_forced_verify_profile(spec.id)
            if forced_verify_profile is _UNSET
            else forced_verify_profile
        )
        return resolve_verify_plan(
            self.config,
            spec,
            stage=stage,
            forced_verify_profile=forced,
            cli_cmd=cli_cmd,
        )

    def match_verify_profile(
        self,
        spec: SpecContract,
        *,
        forced_verify_profile: str | None = _UNSET,
    ) -> VerifyProfileRule | None:
        return self.resolve_verify_plan(
            spec, stage="converge", forced_verify_profile=forced_verify_profile
        ).effective_profile

    def resolve_verify_commands(
        self,
        spec: SpecContract,
        *,
        stage: str,
        forced_verify_profile: str | None = _UNSET,
    ) -> tuple[str, ...]:
        return self.resolve_verify_plan(
            spec, stage=stage, forced_verify_profile=forced_verify_profile
        ).commands

    def resolve_verify_cmd(
        self,
        spec: SpecContract,
        *,
        stage: str,
        forced_verify_profile: str | None = _UNSET,
    ) -> str:
        return self.resolve_verify_plan(
            spec, stage=stage, forced_verify_profile=forced_verify_profile
        ).display_command

    def resolve_fast_verify_cmd(
        self,
        spec: SpecContract,
        *,
        forced_verify_profile: str | None = _UNSET,
    ) -> str | None:
        return self.resolve_verify_plan(
            spec, stage="dispatch", forced_verify_profile=forced_verify_profile
        ).fast_verify_cmd

    def resolve_verify_timeout_sec(
        self,
        spec: SpecContract,
        *,
        forced_verify_profile: str | None = _UNSET,
    ) -> int:
        return self.resolve_verify_plan(
            spec, stage="converge", forced_verify_profile=forced_verify_profile
        ).timeout_sec

    def build_verify_context(
        self,
        spec: SpecContract,
        *,
        base_sha: str | None = None,
        target_sha: str | None = None,
        head_sha: str | None = None,
        verify_stage: str | None = None,
        forced_verify_profile: str | None = _UNSET,
    ) -> VerifyContext:
        forced = (
            self.get_forced_verify_profile(spec.id)
            if forced_verify_profile is _UNSET
            else forced_verify_profile
        )
        return build_verify_context(
            self.config,
            spec,
            base_sha=base_sha,
            target_sha=target_sha,
            head_sha=head_sha,
            verify_stage=verify_stage,
            forced_verify_profile=forced,
        )

    def verify_worktree(
        self,
        spec: SpecContract,
        worktree_path: Path,
        *,
        stage: str = "dispatch",
        verify_cmd: str | None = None,
    ) -> CommandExecutionResult:
        return run_worktree_verify(
            self.sandbox,
            self.config,
            spec,
            worktree_path,
            stage=stage,
            verify_cmd=verify_cmd,
            forced_verify_profile=self.get_forced_verify_profile(spec.id),
        )

    def verify_executor(self) -> VerifyExecutor | None:
        """Return the sandbox's `VerifyExecutor` if present."""
        executor = getattr(self.sandbox, "verify_executor", None)
        return executor if isinstance(executor, VerifyExecutor) else None

    def verify_executor_identity_fields(
        self, verified_identity: str | None = None
    ) -> tuple[str, str, str | None]:
        """Return `(mode, config_fingerprint, runtime_identity)` for the active verify executor."""
        executor = self.verify_executor()
        cfg_exec = self.config.verify_executor
        if executor is not None and (
            executor.mode == cfg_exec.mode or cfg_exec.mode == VerifyExecutorMode.HOST
        ):
            return (
                executor.mode.value,
                executor.config_fingerprint(),
                verified_identity or executor.runtime_identity(),
            )
        return (
            cfg_exec.mode.value,
            verify_executor_config_fingerprint(cfg_exec),
            verified_identity or (executor.runtime_identity() if executor is not None else None),
        )

    def verify_executor_allows_same_host_reuse(self) -> bool:
        """Return True iff the active executor and config allow same-host verification reuse."""
        executor = self.verify_executor()
        runtime_id = executor.runtime_identity() if executor is not None else None
        if executor is not None and not executor.allows_same_host_reuse():
            return False
        return config_allows_same_host_reuse(
            self.config.verify_executor, runtime_identity=runtime_id
        )

    def verify_executor_allows_cross_host_reuse(self) -> bool:
        """Return True iff the active executor and config allow cross-host verification reuse."""
        executor = self.verify_executor()
        if executor is not None and not executor.allows_cross_host_reuse():
            return False
        return config_allows_cross_host_reuse(self.config.verify_executor)

    def verify_executor_allows_reuse(self, *, source_host: str | None = None) -> bool:
        """Return True iff verification evidence from `source_host` may be reused on this host."""
        if not self.verify_executor_allows_same_host_reuse():
            return False
        cleaned = source_host.strip() if isinstance(source_host, str) else ""
        if not cleaned or cleaned != self.config.resolved_host_id():
            return self.verify_executor_allows_cross_host_reuse()
        return True

    def resolve_verify_profile(
        self,
        spec: SpecContract,
        *,
        stage: str,
        verified_identity: str | None = None,
        forced_verify_profile: str | None = _UNSET,
    ) -> str:
        plan = self.resolve_verify_plan(
            spec, stage=stage, forced_verify_profile=forced_verify_profile
        )
        exec_mode, exec_config_fp, exec_runtime_id = self.verify_executor_identity_fields(
            verified_identity
        )
        stage_sensitive = (
            bool(self.config.verify_profiles)
            or plan.forced_verify_profile_name is not None
            or plan.reads_stage
            or not (
                config_allows_same_host_reuse(
                    self.config.verify_executor, runtime_identity=verified_identity
                )
                if verified_identity
                else self.verify_executor_allows_same_host_reuse()
            )
        )
        payload: dict[str, object] = {
            "verify_cmd": plan.commands[0] if len(plan.commands) == 1 else list(plan.commands),
            "verify_commands": list(plan.commands),
            "fast_verify_cmd": plan.fast_verify_cmd,
            "verify_profile": plan.profile_name,
            "forced_verify_profile": plan.forced_verify_profile_name,
            "timeout_sec": plan.timeout_sec,
            "verify_idle_timeout_sec": self.config.verify_idle_timeout_sec,
            "target_branch": spec.target_branch,
            "submodules": self.config.submodules.value,
            "verify_env_passthrough": sorted(self.config.verify_env_passthrough),
            "verify_executor_mode": exec_mode,
            "verify_executor_config_fingerprint": exec_config_fp,
            "verify_executor_runtime_identity": exec_runtime_id,
            "stage": stage if stage_sensitive else None,
        }
        if self.config.verify_env_passthrough:
            from forgecruise.detect import strip_host_toolchain_env

            payload["passthrough_values"] = resolve_verify_passthrough_env(
                strip_host_toolchain_env(os.environ),
                verify_env_passthrough=self.config.verify_env_passthrough,
                forbidden_keys=self.config.configured_credential_env_keys(),
            )
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def boundary_policy_digest(self) -> str:
        """Return deterministic SHA-256 digest over effective boundary policy settings."""
        return compute_boundary_policy_digest(
            self.config.protected_paths, self.config.boundary_policy
        )

    def is_worktree_retained_on_needs_human(self) -> bool:
        """Return False when Orca worktree retention on `needs_human` is explicitly disabled."""
        return not (
            self.config.sandbox == SandboxKind.ORCA
            and self.config.orca is not None
            and not self.config.orca.keep_worktree_on_needs_human
        )

    def resolve_council_plan(
        self,
        spec: SpecContract,
        *,
        stage: str,
        review_runner: AgentRunner | None = None,
        skip_review: bool = False,
    ) -> CouncilExecutionPlan:
        """Resolve the Council execution plan for `spec` and `stage`."""
        eff_runner = (
            review_runner
            if review_runner is not None
            else (self.converge_review_runner if stage == "converge" else self.review_runner)
        )
        eff_model, eff_effort = self.resolve_review_model_effort(spec, stage=stage)
        return resolve_council_execution_plan(
            config=self.config,
            spec=spec,
            stage=stage,
            primary_runner=eff_runner,
            primary_model=eff_model,
            primary_effort=eff_effort,
            skip_review=skip_review,
        )

    def build_council_bound_targets(
        self,
        plan: CouncilExecutionPlan,
        *,
        primary_runner: AgentRunner,
        spec: SpecContract | None = None,
        stage: str = "converge",
    ) -> tuple[tuple[BoundCouncilTarget, ...], BoundCouncilTarget | None]:
        """Bind each `plan.members` slot and the stage primary runner with zero leakage."""
        from forgecruise.ade.orca import OrcaAgentRunner
        from forgecruise.runners.antigravity import AntigravityRunner
        from forgecruise.runners.codex import CodexRunner

        if isinstance(primary_runner, OrcaAgentRunner):
            raise ValueError("Orca cannot participate in Council review")

        actual_primary_kind = infer_runner_kind(primary_runner)
        runner_override = (
            RunnerKind(actual_primary_kind)
            if actual_primary_kind in {kind.value for kind in RunnerKind}
            else None
        )
        _resolved_kind, stage_model, stage_effort, _source = resolve_stage_runner_config(
            self.config,
            "review",
            spec=spec,
            execution_stage=stage,
            runner_override=runner_override,
        )
        eff_primary_model = (
            stage_model if stage_model is not None else getattr(primary_runner, "model", None)
        )
        eff_primary_effort = (
            stage_effort if stage_effort is not None else getattr(primary_runner, "effort", None)
        )
        primary_target = BoundCouncilTarget(
            source="primary",
            member_index=None,
            member=ResolvedCouncilMember(
                runner_kind=actual_primary_kind,
                model=eff_primary_model,
                effort=eff_primary_effort,
                source="primary",
            ),
            runner=primary_runner,
            executable=_extract_runner_executable(primary_runner),
        )

        configured_runners: list[AgentRunner] | None = None
        if self.config.review_policy.council.members:
            if len(self.council_member_runners) == len(plan.members):
                configured_runners = list(self.council_member_runners)
            else:
                from forgecruise.factory import build_council_member_runners

                configured_runners = build_council_member_runners(self.config) or []

        peer_cache: dict[str, AgentRunner] = {}
        targets: list[BoundCouncilTarget] = []
        for idx, member in enumerate(plan.members):
            if configured_runners is not None:
                runner = configured_runners[idx]
                if isinstance(runner, OrcaAgentRunner):
                    raise ValueError("Orca cannot participate in Council review")
            elif member.source == "primary":
                runner = primary_runner
            else:
                cached = peer_cache.get(member.runner_kind)
                if cached is not None:
                    runner = cached
                elif member.runner_kind == RunnerKind.CODEX.value:
                    runner = CodexRunner(
                        model=None,
                        effort=None,
                        review_timeout_sec=self.config.review_timeout_sec,
                        agent_idle_timeout_sec=self.config.agent_idle_timeout_sec,
                    )
                    peer_cache[member.runner_kind] = runner
                elif member.runner_kind == RunnerKind.ANTIGRAVITY.value:
                    runner = AntigravityRunner(
                        model=None,
                        effort=None,
                        review_timeout_sec=self.config.review_timeout_sec,
                        agent_idle_timeout_sec=self.config.agent_idle_timeout_sec,
                    )
                    peer_cache[member.runner_kind] = runner
                else:
                    raise ValueError(f"Unsupported auto-peer Council runner: {member.runner_kind}")
            targets.append(
                BoundCouncilTarget(
                    source=member.source,
                    member_index=idx,
                    member=member,
                    runner=runner,
                    executable=_extract_runner_executable(runner),
                )
            )
        return tuple(targets), primary_target

    def build_council_runner_resolver(
        self,
        plan: CouncilExecutionPlan,
        *,
        primary_runner: AgentRunner,
    ) -> Callable[[int, ResolvedCouncilMember], AgentRunner]:
        """Return a thread-safe per-member runner resolver honoring zero cross-CLI leakage."""
        targets, _primary = self.build_council_bound_targets(plan, primary_runner=primary_runner)

        def _resolve(idx: int, _member: ResolvedCouncilMember) -> AgentRunner:
            target = targets[idx % len(targets)]
            return target.runner  # type: ignore[no-any-return]

        return _resolve

    def verification_fingerprint(
        self,
        spec: SpecContract,
        head: str | None,
        stage: str = "converge",
        *,
        boundary_approval: BoundaryApprovalGrant | None = None,
        council_plan: CouncilExecutionPlan | None = None,
        verified_identity: str | None = None,
        resolved_verify_profile: str | None = None,
    ) -> str:
        grant_digest: str | None = None
        if boundary_approval is not None:
            grant_canonical = json.dumps(
                boundary_approval.model_dump(mode="json"),
                sort_keys=True,
                separators=(",", ":"),
            )
            grant_digest = hashlib.sha256(grant_canonical.encode("utf-8")).hexdigest()
        active_plan = (
            council_plan
            if council_plan is not None
            else self.resolve_council_plan(spec, stage=stage)
        )
        fields = [
            # Callers may retain the original draft object after mark_ready().
            # Lifecycle eligibility is checked against the live Spec separately.
            compute_spec_sha(spec.model_copy(update={"status": SpecStatus.READY})),
            head,
            resolved_verify_profile
            if resolved_verify_profile is not None
            else self.resolve_verify_profile(
                spec, stage=stage, verified_identity=verified_identity
            ),
            self.resolve_review_profile(spec=spec, stage=stage),
            self.config.review_policy.model_dump(mode="json"),
            self.config.protected_paths,
            self.boundary_policy_digest(),
            grant_digest,
            active_plan.plan_digest(),
        ]
        return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()

    def validate_retained_worktree(self, run: RunRecord) -> Path:
        """Verify both directions of Git's linked-worktree registration before reuse."""
        raw_wt = (run.worktree_path or "").strip()
        if not raw_wt:
            raise ValueError(f"Missing retained worktree path for {run.id}")
        wt = Path(raw_wt)
        if wt.is_symlink() or not wt.exists() or not wt.is_dir():
            raise ValueError(f"Invalid managed worktree for {run.id}: {wt}")
        wt_resolved = wt.resolve(strict=True)
        repo_resolved = self.repo_root.resolve(strict=True)
        if (
            wt_resolved == repo_resolved
            or (wt / ".git").is_symlink()
            or not (wt / ".git").is_file()
        ):
            raise ValueError(f"Invalid managed worktree for {run.id}: {wt}")
        if run.ade_provider != "orca":
            expected_resolved = self.sandbox.worktree_path_for(run.spec_id).resolve()
            if wt_resolved != expected_resolved:
                raise ValueError(f"Invalid managed worktree for {run.id}: {wt}")
        common = Path(
            self.run_target_git(
                ["rev-parse", "--path-format=absolute", "--git-common-dir"], check=True
            ).stdout.rstrip("\n")
        ).resolve(strict=True)
        admin = Path(
            self.run_target_git(
                ["rev-parse", "--absolute-git-dir"], cwd=wt, check=True
            ).stdout.rstrip("\n")
        ).resolve(strict=True)
        gitdir_file = admin / "gitdir"
        if (
            admin.parent != common / "worktrees"
            or gitdir_file.is_symlink()
            or not gitdir_file.is_file()
        ):
            raise ValueError(f"Worktree is not registered to the managed repository: {wt}")
        try:
            recorded_gitdir = Path(gitdir_file.read_text(encoding="utf-8").rstrip("\n")).resolve(
                strict=True
            )
            wt_common = Path(
                self.run_target_git(
                    ["rev-parse", "--path-format=absolute", "--git-common-dir"],
                    cwd=wt,
                    check=True,
                ).stdout.rstrip("\n")
            ).resolve(strict=True)
        except OSError as exc:
            raise ValueError(f"Worktree is not registered to the managed repository: {wt}") from exc
        if recorded_gitdir != (wt_resolved / ".git") or wt_common != common:
            raise ValueError(f"Worktree is not registered to the managed repository: {wt}")
        branch = self.run_target_git(["symbolic-ref", "-q", "HEAD"], cwd=wt)
        if branch.stdout.strip() != f"refs/heads/{run.branch_name}":
            raise ValueError(f"Worktree branch mismatch for {run.id}")
        if self.sandbox.get_head_sha(wt) != run.head_sha:
            raise ValueError(f"Worktree HEAD drifted for {run.id}")
        if self.run_target_git(
            ["status", "--porcelain", "--untracked-files=all"], cwd=wt, check=True
        ).stdout:
            raise ValueError(f"Retained worktree for {run.id} is not clean")
        return wt

    def _evaluate_promotion_envelope_without_worktree(
        self, run: RunRecord, envelope: SpecContract, *, spec_sha: str
    ) -> PathBoundaryCheck:
        """Evaluate committed `audit_base_sha..head_sha` diff against live Promotion envelope."""
        effective_base = run.base_sha
        assert effective_base and run.head_sha
        from forgecruise.workspace import GitWorktreeSandbox

        if isinstance(self.sandbox, GitWorktreeSandbox):
            try:
                with self.sandbox._verification_checkout(run.head_sha) as checkout:
                    return self.sandbox.check_path_boundaries(
                        checkout,
                        effective_base,
                        envelope,
                        expected_head_sha=run.head_sha,
                        grant=run.boundary_approval,
                        spec_sha=spec_sha,
                    )
            except (WorkspaceError, OSError, ValueError):
                pass
        return PathBoundaryCheck(
            passed=False,
            reason="Cannot verify pinned Promotion tree",
            nonwaivable_reasons=[BoundaryNonWaivableReason.MISSING_BOUNDARY_EVIDENCE],
        )

    def _is_prior_squash_base_intact(
        self, spec: SpecContract, audit_base_sha: str, target_sha: str
    ) -> bool:
        """Return True iff `audit_base_sha` is a prior promoted head still landed on target."""
        from forgecruise.engine.promotion import PromotionEnvelope

        if not spec.promote_from:
            return False
        return audit_base_sha in PromotionEnvelope(self)._prior_promoted_source_heads(
            spec.promote_from,
            spec.target_branch,
            self.spec_store.list_specs(include_archived=True),
            target_sha=target_sha,
        )

    def verify_merge_trial(
        self,
        trial: MergeTrial,
        verify_cmd: str | Sequence[str],
        *,
        stop_event: threading.Event | None,
        verify_context: VerifyContext | None = None,
        timeout_sec: int | None = None,
    ) -> CommandExecutionResult:
        """Use a fresh checkout of the audited tree, never a second branch-based merge."""
        from forgecruise.workspace import GitWorktreeSandbox

        if not isinstance(self.sandbox, GitWorktreeSandbox):
            raise WorkspaceError("Pinned merge checkout unavailable")
        commands = (verify_cmd,) if isinstance(verify_cmd, str) else tuple(verify_cmd)
        pinned_ctx = VerifyContext(
            target_branch=verify_context.target_branch if verify_context is not None else None,
            base_sha=trial.target_sha,
            head_sha=trial.head_sha,
            target_sha=trial.target_sha,
            spec_id=verify_context.spec_id if verify_context is not None else None,
            spec_kind=verify_context.spec_kind if verify_context is not None else None,
            verify_stage=(
                verify_context.verify_stage
                if verify_context is not None and verify_context.verify_stage is not None
                else "merge_trial"
            ),
            verify_profile=verify_context.verify_profile if verify_context is not None else None,
        )

        git_sandbox = self.sandbox

        def _run_one(cmd: str, step_timeout: int | None) -> CommandExecutionResult:
            with git_sandbox._verification_checkout(trial.checkout_sha) as checkout:
                return call_with_optional_stop_event(
                    git_sandbox.run_verify,
                    checkout,
                    cmd,
                    stop_event=stop_event,
                    verify_context=pinned_ctx,
                    timeout_sec=step_timeout,
                )

        return run_verify_commands_supervised(
            commands,
            run_one=_run_one,
            timeout_sec=timeout_sec,
            stop_event=stop_event,
        )

    def _snapshot_tree_entries(
        self, checkout: Path, ref: str, paths: Sequence[str]
    ) -> dict[str, tuple[str, str]]:
        """Snapshot exact `(mode, oid)` tree entries for regular files and validated symlinks."""
        from forgecruise.workspace import _lookup_pinned_blobs_batch

        entries = _lookup_pinned_blobs_batch(
            checkout, ref, paths, git_bin=self.git_ops._git_bin, allow_symlinks=True
        )
        return {
            path: (mode, oid)
            for path, (oid, mode) in entries.items()
            if mode is not None and oid is not None
        }

    def _verify_promotion_rebase_replay_tree(
        self, target_sha: str, head_sha: str, expected_tree_oid: str
    ) -> None:
        """Verify that `MergeStrategy.REBASE` replays to the exact audited tree."""
        has_merges = (
            self.run_target_git(
                ["rev-list", "--merges", "--count", f"{target_sha}..{head_sha}"],
                check=True,
            ).stdout.strip()
            != "0"
        )
        is_ff = (
            self.run_target_git(
                ["merge-base", "--is-ancestor", target_sha, head_sha], check=False
            ).returncode
            == 0
        )
        if is_ff and not has_merges:
            head_tree = self.run_target_git(
                ["rev-parse", f"{head_sha}^{{tree}}"], check=True
            ).stdout.strip()
            if head_tree != expected_tree_oid:
                raise WorkspaceError("Rebase replay tree differs from the audited merge tree.")
            return

        commits = [
            line.strip()
            for line in self.run_target_git(
                [
                    "rev-list",
                    "--reverse",
                    "--topo-order",
                    "--no-merges",
                    f"{target_sha}..{head_sha}",
                ],
                check=True,
            ).stdout.splitlines()
            if line.strip()
        ]
        if not commits:
            raise WorkspaceError(
                "Rebase replay has no non-merge commits to replay onto target_branch."
            )
        current_tip = target_sha
        final_tree = ""
        for commit_oid in commits:
            parents_line = self.run_target_git(
                ["rev-list", "--parents", "-n", "1", commit_oid], check=True
            ).stdout.strip()
            parent_tokens = parents_line.split()
            if len(parent_tokens) >= 2:
                cmd = [
                    "merge-tree",
                    "--write-tree",
                    f"--merge-base={parent_tokens[1]}",
                    current_tip,
                    commit_oid,
                ]
            else:
                cmd = [
                    "merge-tree",
                    "--write-tree",
                    "--allow-unrelated-histories",
                    current_tip,
                    commit_oid,
                ]
            mt = self.run_target_git(cmd, check=False)
            mt_result = classify_merge_tree_write_result(mt.returncode, mt.stdout, mt.stderr)
            if mt_result.status == "conflict":
                detail_suffix = f": {mt_result.detail}" if mt_result.detail else ""
                raise WorkspaceError(
                    f"Rebase replay conflict while replaying {commit_oid[:8]} onto "
                    f"target_branch{detail_suffix}"
                )
            if mt_result.status != "clean" or mt_result.tree_oid is None:
                raise WorkspaceError(
                    f"Rebase replay failed while replaying {commit_oid[:8]} onto "
                    f"target_branch: {mt_result.detail}"
                )
            final_tree = mt_result.tree_oid
            current_tip = self.run_target_git(
                [
                    "-c",
                    "user.name=ForgeCruise",
                    "-c",
                    "user.email=agent@forgecruise.local",
                    "commit-tree",
                    final_tree,
                    "-p",
                    current_tip,
                    "-m",
                    f"Audit replay {commit_oid[:8]}",
                ],
                check=True,
            ).stdout.strip()
        if final_tree != expected_tree_oid:
            raise WorkspaceError(
                "Rebase replay tree differs from the audited merge tree; linearize "
                "the branch or use 'merge'/'squash'."
            )

    def _check_promotion_target_history(
        self, spec: SpecContract, base_sha: str, target_sha: str
    ) -> str | None:
        """Reject target branch rollbacks or non-linear history divergence from `base_sha`."""
        if not target_sha or target_sha == base_sha:
            return None
        anc = self.run_target_git(
            ["merge-base", "--is-ancestor", base_sha, target_sha], check=False
        )
        if anc.returncode != 0 and not self._is_prior_squash_base_intact(
            spec, base_sha, target_sha
        ):
            return (
                "Promotion target branch history moved backward or diverged from audited "
                "base_sha; retry to re-audit."
            )
        return None

    def _remap_boundary_grant_for_merge_tree(
        self,
        checkout: Path,
        run: RunRecord,
        target_sha: str,
        digest: str,
    ) -> BoundaryApprovalGrant | None:
        """Remap a matching `run.boundary_approval` onto `target_sha` for merge-tree checks."""
        grant = run.boundary_approval
        if grant is None or grant.spec_sha != digest or not run.base_sha or not run.head_sha:
            return None
        # The source check bound the grant to the original base. Only reuse
        # entries whose literal pre/post images also match target..merge.
        verified = self.sandbox.verify_boundary_grant(
            checkout,
            run.base_sha,
            run.head_sha,
            digest,
            self.boundary_policy_digest(),
            grant,
        )
        if not verified:
            return None
        return grant.model_copy(
            update={
                "base_sha": target_sha,
                "approved_entries": [
                    entry for entry in grant.approved_entries if entry.path in verified
                ],
            }
        )

    def _review_merge_signals(
        self,
        run: RunRecord,
        envelope: SpecContract,
        checkout: Path,
        trial: MergeTrial,
        source: PathBoundaryCheck,
        merged: PathBoundaryCheck,
    ) -> None:
        """Fail closed deterministically if target-relative merge alters review-sensitive files.

        Never runs a synchronous LLM review inside `audit_promotion` (which executes on the
        scheduler control thread and during `run_approve_pr`). Only Promotions may skip this audit.
        """
        if envelope.is_promotion and not envelope.integration_review:
            return
        assert run.base_sha
        paths = sorted(
            set(
                merged.added_test_files
                + merged.modified_or_deleted_test_files
                + merged.verification_control_files
                + merged.advisory_outside_allowed
            )
        )
        new_warning = merged.diff_stats.exceeds_budget and not source.diff_stats.exceeds_budget
        is_promo_trial_merge = (
            envelope.is_promotion
            and bool(envelope.promote_from)
            and envelope.base_sync_strategy == BaseSyncStrategy.TRIAL_MERGE
        )
        drifting_paths: list[str] = []
        if paths and (not new_warning or is_promo_trial_merge):
            before = self._snapshot_tree_entries(checkout, trial.target_sha, paths)
            after = self._snapshot_tree_entries(checkout, trial.checkout_sha, paths)
            base_before = self._snapshot_tree_entries(checkout, run.base_sha, paths)
            head_after = self._snapshot_tree_entries(checkout, trial.head_sha, paths)
            present = before.keys() | after.keys()
            if (
                not new_warning
                and set(paths) == present
                and before == base_before
                and after == head_after
            ):
                return
            drifting_paths = [
                path
                for path in paths
                if (
                    path not in present
                    or before.get(path) != base_before.get(path)
                    or after.get(path) != head_after.get(path)
                )
            ]
        elif not new_warning:
            return

        if is_promo_trial_merge:
            paths_detail = ""
            if drifting_paths:
                preview = ", ".join(drifting_paths[:5])
                if len(drifting_paths) > 5:
                    preview = f"{preview} (+{len(drifting_paths) - 5} more)"
                paths_detail = f" ({preview})"
            raise WorkspaceError(
                "Target-relative merge changed review-sensitive test, control, or advisory "
                f"files{paths_detail}; merge {envelope.target_branch!r} into "
                f"{envelope.promote_from!r} (or set base_sync_strategy: merge_base) and retry "
                f"Promotion {envelope.id}."
            )

        raise WorkspaceError(
            "Target-relative merge changed review-sensitive test, control, or advisory files; "
            "retry to re-audit against the updated target branch."
        )

    def preflight_promotion_target_drift(
        self,
        spec: SpecContract,
        run: RunRecord,
        wt_path: Path,
        *,
        target_sha: str,
        digest: str,
        envelope: SpecContract,
    ) -> str | MergeConflictInfo | None:
        """Fail fast before holistic review if a `trial_merge` target drifted on sensitive files."""
        from forgecruise.workspace import GitWorktreeSandbox

        if (
            not spec.is_promotion
            or not spec.promote_from
            or not spec.integration_review
            or spec.base_sync_strategy != BaseSyncStrategy.TRIAL_MERGE
            or not run.base_sha
            or not run.head_sha
            or not target_sha
            or target_sha == run.base_sha
            or not isinstance(self.sandbox, GitWorktreeSandbox)
        ):
            return None

        try:
            # Step 1 (Ancestry / Rollback Guard): rollback/divergence wins unconditionally.
            if history_err := self._check_promotion_target_history(spec, run.base_sha, target_sha):
                return history_err

            # Step 2 (Gate #2 Source Boundary Precedence): never mask Gate #2 with Gate #3 drift.
            valid_grant = (
                run.boundary_approval
                if (run.boundary_approval is not None and run.boundary_approval.spec_sha == digest)
                else None
            )
            source = self.sandbox.check_path_boundaries(
                wt_path,
                run.base_sha,
                envelope,
                grant=valid_grant,
                expected_head_sha=run.head_sha,
                spec_sha=digest,
            )
            if not source.passed:
                return None

            # Step 3 (Merge-Tree Probe & Gate #2 Merged Boundary Precedence)
            probe = self.sandbox.probe_merge_tree(target_sha, run.head_sha)
            if probe.status == "conflict":
                files = (
                    ", ".join(probe.conflict_files)
                    if probe.conflict_files
                    else "(unresolved conflicts)"
                )
                return MergeConflictInfo(
                    target_branch=spec.target_branch,
                    target_sha=probe.target_sha or target_sha,
                    head_sha=probe.head_sha or run.head_sha,
                    conflict_files=probe.conflict_files,
                    reason=(
                        f"Promotion branch {spec.promote_from!r} has merge conflicts with "
                        f"{spec.target_branch!r} in: {files}"
                    ),
                    eval_spec=envelope,
                )
            if probe.status != "clean" or not probe.tree_oid:
                detail = probe.error or "git merge-tree failed"
                return f"Cannot audit merge tree: {detail}"

            merged_sha = self.run_target_git(
                [
                    "-c",
                    "user.name=ForgeCruise",
                    "-c",
                    "user.email=agent@forgecruise.local",
                    "commit-tree",
                    probe.tree_oid,
                    "-p",
                    target_sha,
                    "-p",
                    run.head_sha,
                    "-m",
                    "Preflight promotion target drift",
                ],
                check=True,
            ).stdout.strip()
            with self.sandbox._verification_checkout(merged_sha) as checkout:
                remapped_grant = self._remap_boundary_grant_for_merge_tree(
                    checkout, run, target_sha, digest
                )
                merged = self.sandbox.check_path_boundaries(
                    checkout,
                    target_sha,
                    envelope,
                    expected_head_sha=merged_sha,
                    spec_sha=digest,
                    grant=remapped_grant,
                )
                if not merged.passed:
                    return None
                self._review_merge_signals(
                    run,
                    envelope,
                    checkout,
                    MergeTrial(target_sha, run.head_sha, merged_sha, digest),
                    source,
                    merged,
                )
            return None
        except (
            WorkspaceError,
            OSError,
            ValueError,
            subprocess.CalledProcessError,
        ) as exc:
            return f"Cannot audit merge tree: {exc}"

    def _check_merge_tree(
        self,
        run: RunRecord,
        envelope: SpecContract,
        target_sha: str,
        digest: str,
        source: PathBoundaryCheck,
    ) -> tuple[PathBoundaryCheck | None, MergeTrial | MergeConflictInfo]:
        """Audit Git's target-first merge result, including edits relocated by renames."""
        from forgecruise.workspace import GitWorktreeSandbox

        assert run.head_sha and run.base_sha
        if not isinstance(self.sandbox, GitWorktreeSandbox):
            raise WorkspaceError("Pinned merge checkout unavailable")
        probe = self.sandbox.probe_merge_tree(target_sha, run.head_sha)
        if probe.status == "conflict":
            files = (
                ", ".join(probe.conflict_files)
                if probe.conflict_files
                else "(unresolved conflicts)"
            )
            reason = (
                f"Promotion branch {envelope.promote_from!r} has merge conflicts with "
                f"{envelope.target_branch!r} in: {files}"
                if envelope.is_promotion and envelope.promote_from
                else f"Target branch {envelope.target_branch!r} advanced with Git merge "
                f"conflicts for {envelope.id} in: {files}"
            )
            return None, MergeConflictInfo(
                target_branch=envelope.target_branch,
                target_sha=probe.target_sha or target_sha,
                head_sha=probe.head_sha or run.head_sha,
                conflict_files=probe.conflict_files,
                reason=reason,
                eval_spec=envelope,
            )
        if probe.status != "clean" or not probe.tree_oid:
            raise WorkspaceError(probe.error or "git merge-tree failed")
        # A dangling commit lets the regular checkout guards inspect precisely this
        # tree without moving a branch or mutating the retained source worktree.
        merged_sha = self.run_target_git(
            [
                "-c",
                "user.name=ForgeCruise",
                "-c",
                "user.email=agent@forgecruise.local",
                "commit-tree",
                probe.tree_oid,
                "-p",
                target_sha,
                "-p",
                run.head_sha,
                "-m",
                "Audit pinned merge",
            ],
            check=True,
        ).stdout.strip()
        with self.sandbox._verification_checkout(merged_sha) as checkout:
            grant = self._remap_boundary_grant_for_merge_tree(checkout, run, target_sha, digest)
            merged = self.sandbox.check_path_boundaries(
                checkout,
                target_sha,
                envelope,
                expected_head_sha=merged_sha,
                spec_sha=digest,
                grant=grant,
            )

            trial = MergeTrial(target_sha, run.head_sha, merged_sha, digest)
            if merged.passed:
                self._review_merge_signals(run, envelope, checkout, trial, source, merged)
            return merged, trial

    def audit_merge_tree(
        self,
        spec: SpecContract,
        run: RunRecord,
        target_sha: str,
        digest: str,
        live_boundary: PathBoundaryCheck,
        *,
        envelope: SpecContract | None = None,
    ) -> RunRecord | MergeTrial | MergeConflictInfo:
        """Check the exact target-relative tree before verification or landing."""
        if not run.head_sha:
            return self.pause_cb(spec, run, "Missing merge authorization inputs")
        merge_strategy = self.resolve_merge_strategy(spec)
        try:
            audit_run = run
            if not run.base_sha:
                # Legacy ordinary runs may lack a recorded base. Never infer a grant base.
                if spec.is_promotion or run.boundary_approval is not None:
                    raise WorkspaceError("Missing authorized source base")
                bases = self.run_target_git(
                    ["merge-base", "--all", target_sha, run.head_sha], check=True
                ).stdout.splitlines()
                if len(bases) != 1 or not _FULL_HEX_SHA_RE.fullmatch(bases[0]):
                    raise WorkspaceError("Missing unique source merge base")
                audit_run = run.model_copy(update={"base_sha": bases[0]})
            merged, trial_or_conflict = self._check_merge_tree(
                audit_run, envelope or spec, target_sha, digest, live_boundary
            )
            if isinstance(trial_or_conflict, MergeConflictInfo):
                return trial_or_conflict
            assert merged is not None
            trial = trial_or_conflict
            if merged.passed and merge_strategy == MergeStrategy.REBASE:
                expected_tree = self.run_target_git(
                    ["rev-parse", f"{trial.checkout_sha}^{{tree}}"], check=True
                ).stdout.strip()
                self._verify_promotion_rebase_replay_tree(target_sha, run.head_sha, expected_tree)
        except (
            WorkspaceError,
            OSError,
            ValueError,
            subprocess.CalledProcessError,
        ) as exc:
            return self.pause_cb(
                spec,
                run,
                f"Cannot audit merge tree: {exc}",
                handoff_stage=HandoffStage.CONVERGE,
            )
        if merged.passed:
            return trial
        # The scratch tree is not the retained source. Never offer a source waiver
        # for paths introduced by Git's automatic conflict/rename resolution.
        reason = f"Merge violates target-relative boundaries: {merged.reason}"
        merged = merged.model_copy(
            update={
                "waivable": False,
                "nonwaivable_reasons": merged.nonwaivable_reasons
                or [BoundaryNonWaivableReason.WORKTREE_NOT_RETAINED],
            }
        )
        return self.pause_path(
            spec,
            run.model_copy(update={"boundary_approval": None, "pr_approved": False}),
            reason,
            handoff_stage=HandoffStage.CONVERGE,
            boundary_check=merged,
            spec_sha=digest,
        )

    def promotion_envelope_matches(self, run: RunRecord, trial: MergeTrial) -> bool:
        """Rebuild effective permissions against the same refs immediately before landing."""
        from forgecruise.engine.promotion import PromotionEnvelope

        current = self.spec_store.get_spec(run.spec_id)
        if not current.is_promotion or not run.base_sha or run.head_sha != trial.head_sha:
            return False
        try:
            _, _, digest = PromotionEnvelope(self).compute_promotion_envelope_and_digest(
                current,
                source_sha=trial.head_sha,
                target_sha=trial.target_sha,
                audit_base_sha=run.base_sha,
            )
        except WorkspaceError:
            return False
        return digest == trial.envelope_digest

    def regate_promotion(
        self,
        spec: SpecContract,
        run: RunRecord,
        target_sha: str,
        *,
        stop_event: threading.Event | None = None,
    ) -> RunRecord | None:
        if not spec.is_promotion:
            return None
        result = self.audit_promotion(spec, run, target_sha, stop_event=stop_event)
        return result if isinstance(result, RunRecord) else None

    def audit_promotion(
        self,
        spec: SpecContract,
        run: RunRecord,
        target_sha: str,
        *,
        stop_event: threading.Event | None,
    ) -> RunRecord | MergeTrial | MergeConflictInfo:
        """Return a paused run or the exact candidate authorized by the live member envelope."""
        from forgecruise.engine.promotion import PromotionEnvelope

        current = self.spec_store.get_spec(spec.id)
        if not run.head_sha or not run.base_sha or not current.is_promotion:
            return self.pause_cb(spec, run, "Missing Promotion authorization inputs")

        try:
            # Reject target branch rollbacks or non-linear history divergence from `run.base_sha`
            # without attempting to recompute a replacement diff inside `regate_promotion`.
            if history_err := self._check_promotion_target_history(
                current, run.base_sha, target_sha
            ):
                invalidated = run.model_copy(
                    update={
                        "boundary_approval": None,
                        "pr_approved": False,
                        "pause_revision": run.pause_revision + 1,
                    }
                )
                return self.pause_cb(
                    current,
                    invalidated,
                    history_err,
                    handoff_stage=HandoffStage.CONVERGE,
                )

            _, envelope, digest = PromotionEnvelope(self).compute_promotion_envelope_and_digest(
                current,
                source_sha=run.head_sha,
                target_sha=target_sha,
                audit_base_sha=run.base_sha,
            )
        except WorkspaceError as exc:
            invalidated = run.model_copy(
                update={
                    "boundary_approval": None,
                    "pr_approved": False,
                    "pause_revision": run.pause_revision + 1,
                }
            )
            return self.pause_cb(
                current, invalidated, str(exc), handoff_stage=HandoffStage.CONVERGE
            )
        grant = run.boundary_approval
        if grant is not None and digest != grant.spec_sha:
            reason = (
                "Promotion target or member envelope changed. Fresh Gate #2 authorization required."
            )
            invalidated = run.model_copy(
                update={
                    "boundary_approval": None,
                    "pr_approved": False,
                    "pause_revision": run.pause_revision + 1,
                }
            )
            boundary: PathBoundaryCheck | None = None
            if run.worktree_path:
                try:
                    wt = self.validate_retained_worktree(run)
                    candidate = self.sandbox.check_path_boundaries(
                        wt,
                        run.base_sha,
                        envelope,
                        spec_sha=digest,
                        expected_head_sha=run.head_sha,
                    )
                    if not candidate.passed:
                        boundary = candidate
                except (ValueError, WorkspaceError, OSError):
                    boundary = None
            return self.pause_path(
                current,
                invalidated,
                reason,
                handoff_stage=HandoffStage.CONVERGE,
                boundary_check=boundary,
                spec_sha=digest,
            )

        # Check source authorization, including exact grant blobs, before auditing the merge.
        worktree_checked = False
        live_boundary: PathBoundaryCheck | None = None
        if run.worktree_path:
            try:
                wt = self.validate_retained_worktree(run)
                live_boundary = self.sandbox.check_path_boundaries(
                    wt,
                    run.base_sha,
                    envelope,
                    grant=grant,
                    spec_sha=digest,
                    expected_head_sha=run.head_sha,
                )
                worktree_checked = True
            except (ValueError, WorkspaceError, OSError):
                worktree_checked = False
        if not worktree_checked:
            live_boundary = self._evaluate_promotion_envelope_without_worktree(
                run, envelope, spec_sha=digest
            )
        if live_boundary is not None and live_boundary.passed:
            merge_strategy = self.resolve_merge_strategy(current)
            if (
                target_sha == run.base_sha
                and self.run_target_git(
                    ["merge-base", "--is-ancestor", target_sha, run.head_sha], check=False
                ).returncode
                == 0
            ):
                if merge_strategy == MergeStrategy.REBASE:
                    try:
                        expected_tree = self.run_target_git(
                            ["rev-parse", f"{run.head_sha}^{{tree}}"], check=True
                        ).stdout.strip()
                        self._verify_promotion_rebase_replay_tree(
                            target_sha, run.head_sha, expected_tree
                        )
                    except (
                        WorkspaceError,
                        OSError,
                        ValueError,
                        subprocess.CalledProcessError,
                    ) as exc:
                        return self.pause_cb(
                            current,
                            run,
                            f"Cannot audit Promotion rebase replay: {exc}",
                            handoff_stage=HandoffStage.CONVERGE,
                        )
                return MergeTrial(target_sha, run.head_sha, run.head_sha, digest)
            return self.audit_merge_tree(
                current, run, target_sha, digest, live_boundary, envelope=envelope
            )
        invalidated = run.model_copy(
            update={
                "boundary_approval": None,
                "pr_approved": False,
                "pause_revision": run.pause_revision + 1,
            }
        )
        reason = (
            "Promotion target or member envelope changed and no longer authorizes the "
            "candidate diff. Fresh Gate #2 authorization required."
        )
        return self.pause_path(
            current,
            invalidated,
            reason,
            handoff_stage=HandoffStage.CONVERGE,
            boundary_check=live_boundary if worktree_checked else None,
            spec_sha=digest,
        )

    def approval_error(self, spec: SpecContract, run: RunRecord) -> str | None:
        current = self.spec_store.get_spec(spec.id)
        if (
            current.archived
            or current.status != SpecStatus.READY
            or (current.spec_review and not current.spec_approved)
        ):
            return "Spec is no longer eligible for approval"
        if self.store.has_pending_control_intent(
            current.id, (ControlIntentKind.SET_VERIFY_PROFILE,)
        ):
            return PENDING_VERIFY_PROFILE_ERROR
        try:
            expected_fp = self.verification_fingerprint(
                current, run.head_sha, boundary_approval=run.boundary_approval
            )
        except VerifyProfileError as exc:
            return str(exc)
        if not self.store.verification_matches(run.id, expected_fp):
            return "Missing or changed verification evidence, retry to review the current Spec"
        return None

    def resolve_coding_model_effort(
        self, spec: SpecContract, *, stage: str
    ) -> tuple[str | None, ReasoningEffort | None]:
        return resolve_coding_model_effort(self.config, spec, stage=stage)

    def resolve_review_model_effort(
        self, spec: SpecContract | None, *, stage: str
    ) -> tuple[str | None, ReasoningEffort | None]:
        return resolve_review_model_effort(self.config, spec, stage=stage)

    def resolve_review_profile(self, *, stage: str, spec: SpecContract | None = None) -> str:
        return resolve_review_profile(self.config, stage=stage, spec=spec)

    def resolve_effective_runner_identity(
        self,
        stage: RunnerStage,
        *,
        spec: SpecContract | None = None,
        execution_stage: str = "dispatch",
    ) -> EffectiveRunnerIdentity:
        return resolve_effective_runner_identity(
            self.config,
            stage,
            spec=spec,
            execution_stage=execution_stage,
        )

    def safe_get_worktree_metadata(self, worktree_path: Path) -> dict[str, str]:
        return safe_get_worktree_metadata(
            self.sandbox, worktree_path, observer=self.worktree_observer
        )

    def safe_report_worktree_status(
        self,
        worktree_path: Path | str | None,
        *,
        status: str,
        comment: str = "",
        needs_attention: bool = False,
    ) -> None:
        safe_report_worktree_status(
            self.worktree_observer,
            worktree_path,
            status=status,
            comment=comment,
            needs_attention=needs_attention,
        )

    def safe_attach_worktree_reference(
        self, worktree_path: Path | str | None, *, url: str | None, kind: str = "pull_request"
    ) -> None:
        safe_attach_worktree_reference(self.worktree_observer, worktree_path, url=url, kind=kind)

    def publish_handoff_state(
        self,
        *,
        spec: SpecContract,
        run: RunRecord,
        stage: HandoffStage,
        state: HandoffState,
        gate: NeedsHumanGate | None = None,
        reason: str = "",
        error_excerpt: str = "",
        expected_blob_oid: str | None = _UNSET,
    ) -> None:
        if self.is_research_managed(spec.id, spec):
            raise ValueError(
                f"Spec {spec.id} is research-managed and cannot publish generic fc/state "
                "handoff envelopes."
            )
        if not self.handoff_enabled():
            return
        assert self.handoff_channel is not None
        env = build_handoff_envelope(
            project_id=self.project_id,
            spec=spec,
            run=run,
            executor_host=self.config.resolved_host_id(),
            stage=stage,
            state=state,
            gate=gate,
            reason=reason,
            error_excerpt=error_excerpt,
        )
        self.handoff_channel.publish_envelope(
            env, execution_id=run.id, expected_blob_oid=expected_blob_oid
        )

    def finalize_archived_spec(
        self,
        spec_id: str,
        *,
        spec: SpecContract | None = None,
        run: RunRecord | None = None,
    ) -> None:
        """Archive a merged Spec safely (ephemeral worktree when remote) and clear `fc/state`.

        When remote archival is active, publishes `HandoffState.MERGED` first and keeps it
        visible until remote archival succeeds; records `archive.pending_compensation` on
        archival failure or version mismatch rather than dropping state.
        """
        if run is not None:
            self._stop_claim_heartbeat(run.id)
        resolved_spec = spec
        if resolved_spec is None:
            with contextlib.suppress(Exception):
                resolved_spec = self.spec_store.get_spec(spec_id)

        if (
            self.handoff_enabled()
            and resolved_spec is not None
            and run is not None
            and self.control_plane_syncer is not None
            and self.control_plane_syncer.has_remote()
        ):
            with contextlib.suppress(HandoffError):
                self.publish_handoff_state(
                    spec=resolved_spec,
                    run=run,
                    stage=HandoffStage.DONE,
                    state=HandoffState.MERGED,
                    reason=run.status_reason or f"Merged {spec_id}; pending remote archival.",
                )

        if self.control_plane_syncer is not None and self.control_plane_syncer.has_remote():
            expected_sha = compute_spec_sha(resolved_spec) if resolved_spec is not None else None
            try:
                archive_res = self.control_plane_syncer.archive_and_push_spec(
                    spec_id,
                    expected_spec_sha=expected_sha,
                    specs_root=self.spec_store.specs_root,
                )
            except ArchiveVersionMismatchError as exc:
                self.store.append_event(
                    "archive.pending_compensation",
                    f"Paused remote archival for {spec_id} due to Spec version mismatch: {exc}",
                    spec_id=spec_id,
                    run_id=run.id if run is not None else None,
                    payload={"error": str(exc), "version_mismatch": True},
                )
                return
            except HandoffError as exc:
                self.store.append_event(
                    "archive.pending_compensation",
                    f"Remote archival failed for {spec_id}; keeping MERGED handoff state: {exc}",
                    spec_id=spec_id,
                    run_id=run.id if run is not None else None,
                    payload={"error": str(exc), "version_mismatch": False},
                )
                return

            if not archive_res.pushed:
                self.store.append_event(
                    "archive.pending_compensation",
                    (
                        f"Remote archival did not push for {spec_id}; "
                        f"keeping MERGED handoff state ({archive_res.reason})."
                    ),
                    spec_id=spec_id,
                    run_id=run.id if run is not None else None,
                    payload={"reason": archive_res.reason, "version_mismatch": False},
                )
                return

            if self.handoff_enabled():
                assert self.handoff_channel is not None
                with contextlib.suppress(HandoffError):
                    self.handoff_channel.clear_envelope(
                        self.channel_project_id(),
                        spec_id,
                        expected_state=HandoffState.MERGED,
                    )
            return

        # Local-only repository (no remote): archive directly in local specs_root
        with contextlib.suppress(Exception):
            self.spec_store.archive_spec(spec_id)
        if self.handoff_enabled():
            assert self.handoff_channel is not None
            with contextlib.suppress(HandoffError):
                self.handoff_channel.clear_envelope(self.channel_project_id(), spec_id)
        if self.control_plane_syncer is not None:
            with contextlib.suppress(HandoffError):
                self.control_plane_syncer.commit_and_push_archive(
                    spec_id, specs_root=self.spec_store.specs_root
                )

    def set_run_phase(self, run: RunRecord, phase: RunPhase) -> RunRecord:
        updated = self.store.update_run(run.model_copy(update={"phase": phase}))
        self.record_phase_change(updated)
        return updated

    def record_phase_change(self, run: RunRecord) -> None:
        phase = run.phase
        self.store.append_event(
            "run.phase_changed",
            f"Run {run.id} ({run.spec_id}) entered phase {phase.value}.",
            spec_id=run.spec_id,
            run_id=run.id,
            payload={"phase": phase.value},
        )

    def record_step(
        self,
        run_id: str,
        round_num: int,
        kind: StepKind,
        status: StepStatus,
        summary: str,
        *,
        duration_ms: int = 0,
        output_excerpt: str = "",
        diff_excerpt: str = "",
        lessons_injected: list[str] | None = None,
        finished: bool = True,
        outcome_code: str | None = None,
        continuation_index: int | None = None,
        local_exit_code: int | None = None,
        remote_checks_status: CheckStatus | None = None,
        duration_measured: bool | None = None,
    ) -> TimelineStep:
        now = utc_now_iso()
        resolved_outcome = outcome_code
        if resolved_outcome is None and status == StepStatus.PASSED:
            resolved_outcome = StepOutcomeCode.PASSED.value
        resolved_measured = bool(finished) if duration_measured is None else duration_measured
        step = self.store.add_step(
            TimelineStep(
                id=_step_id(),
                run_id=run_id,
                round_num=round_num,
                kind=kind,
                status=status,
                summary=summary,
                duration_ms=duration_ms,
                output_excerpt=output_excerpt,
                diff_excerpt=diff_excerpt,
                lessons_injected=list(lessons_injected or []),
                started_at=now,
                finished_at=now if finished else None,
                outcome_code=resolved_outcome,
                continuation_index=continuation_index,
                local_exit_code=local_exit_code,
                remote_checks_status=remote_checks_status,
                duration_measured=resolved_measured,
            )
        )
        if not finished and status == StepStatus.RUNNING:
            self.ensure_claim_heartbeat(run_id)
        return step

    def finish_step(
        self,
        step: TimelineStep,
        status: StepStatus,
        summary: str,
        *,
        duration_ms: int | None = None,
        output_excerpt: str | None = None,
        lessons_injected: list[str] | None = None,
        outcome_code: str | None = None,
        continuation_index: int | None = None,
        local_exit_code: int | None = None,
        remote_checks_status: CheckStatus | None = None,
        duration_measured: bool | None = None,
    ) -> TimelineStep:
        resolved_outcome = outcome_code
        if resolved_outcome is None and status == StepStatus.PASSED:
            resolved_outcome = StepOutcomeCode.PASSED.value
        resolved_measured = duration_measured
        if resolved_measured is None and duration_ms is not None:
            resolved_measured = True
        updates: dict[str, object] = {
            "status": status,
            "summary": summary,
            "finished_at": utc_now_iso(),
        }
        for key, val in (
            ("duration_ms", duration_ms),
            ("output_excerpt", output_excerpt),
            ("lessons_injected", lessons_injected),
            ("outcome_code", resolved_outcome),
            ("continuation_index", continuation_index),
            ("local_exit_code", local_exit_code),
            ("remote_checks_status", remote_checks_status),
            ("duration_measured", resolved_measured),
        ):
            if val is not None:
                updates[key] = val
        return self.store.update_step(step.model_copy(update=updates))

    def reconcile_running_steps(
        self,
        run_id: str,
        *,
        summary_suffix: str,
        finished_at: str | None = None,
    ) -> int:
        """Mark any lingering `RUNNING` steps for `run_id` as `interrupted_recovery`."""
        return self.store.fail_running_steps(
            run_id,
            summary_suffix=summary_suffix,
            outcome_code=StepOutcomeCode.INTERRUPTED_RECOVERY.value,
            finished_at=finished_at,
        )

    def branch_approval_prompt(
        self, spec: SpecContract, pr_number: int | None, *, checks_passed: bool
    ) -> tuple[str, str]:
        prefix = (
            "All checks and AI review passed"
            if checks_passed
            else "Local verification and AI review passed"
        )
        suffix = f" (PR #{pr_number})" if pr_number is not None else ""
        return (
            f"{prefix}; awaiting human PR approval per branch policy on "
            f"{spec.target_branch!r}{suffix}.",
            f"forgecruise pr approve {spec.id}{self.cli_flag}",
        )

    def pause_needs_human(
        self,
        *,
        spec: SpecContract,
        run: RunRecord,
        gate: NeedsHumanGate,
        reason: str,
        suggested_cli: str,
        handoff_stage: HandoffStage | None = None,
        error_excerpt: str = "",
        boundary_check: PathBoundaryCheck | None = None,
        extra_event_payload: dict[str, Any] | None = None,
    ) -> RunRecord:
        if gate == NeedsHumanGate.AWAITING_PR_APPROVAL:
            if spec.kind == SpecKind.SPIKE:
                reason, suggested_cli = format_spike_pause(spec.id, self.cli_flag)
            elif (
                not self.config.is_protected_branch(spec.target_branch)
                and self.requires_human_approval(spec.target_branch)
                and not run.pr_approved
                and reason.startswith("Waiting for CI checks to pass on ")
                and "checks=failed)" not in reason
            ):
                pr_num = run.pr_number
                if pr_num is None:
                    pr_match = re.search(r"\(PR #(\d+),", reason)
                    if pr_match:
                        pr_num = int(pr_match.group(1))
                checks_passed = "checks=passed)" in reason
                prompt, approve_cli = self.branch_approval_prompt(
                    spec, pr_num, checks_passed=checks_passed
                )
                if self.config.require_checks_on_unprotected and not checks_passed:
                    reason = f"{reason} Branch policy also requires approval via {approve_cli}."
                else:
                    reason, suggested_cli = prompt, approve_cli
        updates: dict[str, Any] = {
            "phase": RunPhase.NEEDS_HUMAN,
            "needs_human_gate": gate,
            "status_reason": reason,
            "suggested_cli": suggested_cli,
            "had_human_intervention": True,
        }
        if boundary_check is not None:
            updates["boundary_check"] = boundary_check
        payload = dict(extra_event_payload or {})
        self._stop_claim_heartbeat(run.id)
        paused = self.store.pause_run(run.model_copy(update=updates), payload)
        self.safe_report_worktree_status(
            paused.worktree_path,
            status="needs_human",
            comment=redact_text(reason),
            needs_attention=True,
        )
        if handoff_stage is not None and self.handoff_enabled():
            with contextlib.suppress(HandoffError, OSError):
                self.publish_handoff_state(
                    spec=spec,
                    run=paused,
                    expected_blob_oid=payload.get("handoff_predecessor", _UNSET),
                    stage=handoff_stage,
                    state=HandoffState.NEEDS_HUMAN,
                    gate=gate,
                    reason=reason,
                    error_excerpt=error_excerpt or reason,
                )
        self.sync_specs()
        return paused

    def pause_cb(
        self,
        spec: SpecContract,
        run: RunRecord,
        reason: str,
        *,
        handoff_stage: HandoffStage | None = None,
        error_excerpt: str = "",
        extra_event_payload: dict[str, Any] | None = None,
    ) -> RunRecord:
        return self.pause_needs_human(
            spec=spec,
            run=run,
            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
            reason=reason,
            suggested_cli=self.build_retry_cli(spec.id),
            handoff_stage=handoff_stage,
            error_excerpt=_excerpt(error_excerpt or reason),
            extra_event_payload=extra_event_payload,
        )

    def should_check_remote_publication(self) -> bool:
        """Return True iff the host adapter or fc/state handoff publishes branches to `origin`."""
        from forgecruise.hosts.local import LocalGitAdapter

        return not isinstance(self.host, LocalGitAdapter) or self.handoff_enabled()

    def ls_remote_branch_sha(self, branch_name: str) -> tuple[bool, str | None]:
        """Return `(ok, sha_or_none)` from authenticated `git ls-remote origin`."""
        return self.git_ops.ls_remote_branch_sha(branch_name)

    def _publication_baseline(self, run: RunRecord) -> dict[str, Any] | None:
        """Distinguish an absent branch or PR from unavailable publication evidence."""
        remote_sha = None
        if self.should_check_remote_publication() and self.has_target_origin():
            ok, remote_sha = self.ls_remote_branch_sha(run.branch_name)
            if not ok:
                # Retry this read once before making a retained candidate retry-only.
                ok, remote_sha = self.ls_remote_branch_sha(run.branch_name)
            if not ok or (remote_sha is not None and not _FULL_HEX_SHA_RE.fullmatch(remote_sha)):
                return None
        try:
            pr = self.host.get_pull_request(branch_name=run.branch_name, pr_number=run.pr_number)
        except Exception:
            # Adapter transport and payload decoding failures both leave publication unknown.
            return None
        if (run.pr_number is not None and (not pr or pr.number != run.pr_number)) or (
            pr and not pr.head_sha
        ):
            return None
        return {
            "publication_remote_sha": remote_sha,
            "publication_pr_number": pr.number if pr else None,
            "publication_pr_sha": pr.head_sha if pr else None,
        }

    def pause_path(
        self,
        spec: SpecContract,
        run: RunRecord,
        reason: str,
        *,
        handoff_stage: HandoffStage | None = None,
        boundary_check: PathBoundaryCheck | None = None,
        spec_sha: str | None = None,
        prev_head_sha: str | None = None,
        review_stage: str | None = None,
    ) -> RunRecord:
        eff_check = (
            boundary_check
            if boundary_check is not None
            else PathBoundaryCheck(
                passed=False,
                changed_files=list(run.changed_files),
                reason=reason,
                nonwaivable_reasons=[BoundaryNonWaivableReason.MISSING_BOUNDARY_EVIDENCE],
            )
        )
        if not self.is_worktree_retained_on_needs_human():
            merged_reasons = sorted(
                {*eff_check.nonwaivable_reasons, BoundaryNonWaivableReason.WORKTREE_NOT_RETAINED},
                key=lambda item: item.value,
            )
            eff_check = PathBoundaryCheck.model_validate(
                {
                    **eff_check.model_dump(mode="python"),
                    "passed": False,
                    "nonwaivable_reasons": merged_reasons,
                }
            )

        extra_payload: dict[str, Any] = {
            "spec_sha": spec_sha or compute_spec_sha(spec),
            "policy_digest": self.boundary_policy_digest(),
            "base_sha": run.base_sha,
            "head_sha": run.head_sha,
            "handoff_mode": self.config.handoff_mode.value,
            "executor_host": run.executor_host,
        }
        if self.handoff_enabled():
            assert self.handoff_channel is not None
            handoff_stage = handoff_stage or (
                HandoffStage.DISPATCH if run.stage == RunStage.DISPATCH else HandoffStage.CONVERGE
            )
            extra_payload["handoff_stage"] = handoff_stage.value
            extra_payload["contract_sha"] = compute_spec_sha(spec)
            # Renewal checks the stop event inside the same fc/state lock as this read.
            # An in-flight write must finish before we pin the predecessor for pause and replay.
            self._stop_claim_heartbeat(run.id)
            try:
                _, extra_payload["handoff_predecessor"] = (
                    self.handoff_channel.get_envelope_with_oid(self.channel_project_id(), spec.id)
                )
            except (HandoffError, OSError):
                handoff_stage = None
                reason += " Cannot pin fc/state predecessor. Retry after restoring access."

        if not spec.is_promotion and eff_check.waivable:
            baseline = self._publication_baseline(run)
            if baseline is None:
                reason += " Publication evidence unavailable. Retry after restoring access."
            else:
                extra_payload.update(baseline)

        if eff_check.waivable and (
            (self.handoff_enabled() and "handoff_predecessor" not in extra_payload)
            or (not spec.is_promotion and "publication_remote_sha" not in extra_payload)
        ):
            eff_check = eff_check.model_copy(
                update={
                    "waivable": False,
                    "nonwaivable_reasons": [BoundaryNonWaivableReason.MISSING_BOUNDARY_EVIDENCE],
                    "reason": reason,
                }
            )
        extra_payload["waivable"] = eff_check.waivable
        extra_payload["nonwaivable_reasons"] = [r.value for r in eff_check.nonwaivable_reasons]

        safe_project_flag = _sanitize_cli_project_flag(self.cli_flag)
        if eff_check.waivable and run.head_sha and _FULL_HEX_SHA_RE.fullmatch(run.head_sha.strip()):
            suggested_cli = (
                f"forgecruise run approve-boundary {shlex.quote(spec.id)} "
                f"--run-id {shlex.quote(run.id)} "
                f"--sha {shlex.quote(run.head_sha.strip())}{safe_project_flag}"
            )
        else:
            suggested_cli = self.build_retry_cli(spec.id)

        if spec.is_promotion and spec.promote_from:
            remote_proc = self.run_target_git(
                ["rev-parse", "--verify", f"refs/remotes/origin/{spec.promote_from}"],
                check=False,
            )
            if remote_proc.returncode == 0 and remote_proc.stdout.strip():
                extra_payload["promote_from_remote_sha"] = remote_proc.stdout.strip().lower()
        if review_stage is not None:
            extra_payload["review_stage"] = review_stage
        if prev_head_sha is not None:
            extra_payload["prev_head_sha"] = prev_head_sha
        return self.pause_needs_human(
            spec=spec,
            run=run,
            gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
            reason=reason,
            suggested_cli=suggested_cli,
            handoff_stage=handoff_stage,
            error_excerpt=reason,
            boundary_check=eff_check,
            extra_event_payload=extra_payload,
        )

    def get_review_orchestrator(self, runner: AgentRunner | None = None) -> ReviewOrchestrator:
        if runner is None or runner is self.review_orchestrator.runner:
            return self.review_orchestrator
        return ReviewOrchestrator(
            sandbox=self.sandbox,
            runner=runner,
            skeptic_verifier_runner=self.skeptic_verifier_runner,
            policy=self.config.review_policy,
            review_timeout_sec=self.config.review_timeout_sec,
            agent_call_semaphore=self.agent_call_semaphore,
        )

    def list_active_runs(self) -> list[RunRecord]:
        return self.store.list_runs(phases=[phase for phase in RunPhase if phase.is_transient])

    def build_retry_cli(self, spec_id: str) -> str:
        return f"forgecruise run retry {spec_id}{self.cli_flag}"
