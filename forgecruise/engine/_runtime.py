"""Shared `EngineRuntime` providing host, profile, step, handoff, ADE, and pause helpers."""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import re
import shlex
import subprocess
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from forgecruise.config import (
    HandoffMode,
    ProjectConfig,
    RunnerKind,
    SandboxKind,
    compute_boundary_policy_digest,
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
    LessonProvider,
    RunnerStage,
    _excerpt,
    _step_id,
    build_handoff_envelope,
    fetch_remote_ci_log,
    is_pr_ready_to_merge,
    resolve_coding_model_effort,
    resolve_effective_runner_identity,
    resolve_merge_strategy,
    resolve_review_model_effort,
    resolve_review_profile,
    resolve_stage_runner_config,
    resolve_verify_cmd,
    safe_attach_worktree_reference,
    safe_get_pull_request,
    safe_get_worktree_metadata,
    safe_post_comment,
    safe_report_worktree_status,
)
from forgecruise.handoff import (
    ArchiveVersionMismatchError,
    ControlPlaneSyncer,
    GitStateChannel,
    HandoffError,
)
from forgecruise.models import (
    BoundaryApprovalGrant,
    BoundaryNonWaivableReason,
    EffectiveRunnerIdentity,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    MergeStrategy,
    NeedsHumanGate,
    PathBoundaryCheck,
    PullRequestInfo,
    PullRequestState,
    ReasoningEffort,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecStatus,
    StepKind,
    StepStatus,
    TimelineStep,
    compute_spec_sha,
    utc_now_iso,
)
from forgecruise.ports import AgentRunner, GitHostAdapter, WorkspaceSandbox, WorktreeObserver
from forgecruise.projections import _sanitize_cli_project_flag
from forgecruise.review import ReviewOrchestrator
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitRepoLocks, WorkspaceError

_FULL_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")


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
        self.repo_locks, self.agent_call_semaphore = repo_locks, agent_call_semaphore
        self.git_ops = TargetGitOps(
            repo_root=repo_root, sandbox=sandbox, host=host, repo_locks=repo_locks
        )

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

    def commit_candidate(self, run: RunRecord, worktree: Path, message: str) -> str:
        before = self.sandbox.get_head_sha(worktree)
        head = self.sandbox.commit_all(worktree, message)
        if head != before:
            self.store.append_event(
                "run.candidate_committed",
                f"Committed candidate {head} on {run.branch_name}.",
                spec_id=run.spec_id,
                run_id=run.id,
                payload={"branch": run.branch_name, "head_sha": head},
            )
        return head

    def record_branch_publication(self, run: RunRecord, head: str) -> None:
        """Only an engine-created and published commit may be superseded on retry."""
        events = self.store.list_events_by_types(["run.candidate_committed"], run_ids=[run.id])
        payload = {"branch": run.branch_name, "head_sha": head}
        if any(event.payload == payload for event in events):
            self.store.append_event(
                "run.branch_published",
                f"Published candidate {head} on {run.branch_name}.",
                spec_id=run.spec_id,
                run_id=run.id,
                payload=payload,
            )

    def push_target_branch_to_origin(
        self,
        cwd: Path,
        branch_name: str,
        *,
        force: bool = False,
        expected_remote_sha: str | None = None,
    ) -> None:
        if expected_remote_sha is not None:
            self.git_ops.push_branch_to_origin(
                cwd,
                branch_name,
                force=force,
                expected_remote_sha=expected_remote_sha,
            )
            return
        self.git_ops.push_branch_to_origin(cwd, branch_name, force=force)

    def push_branch_with_pinned_lease(
        self,
        cwd: Path,
        branch_name: str,
        *,
        expected_remote_sha: str,
    ) -> None:
        self.git_ops.push_branch_with_pinned_lease(
            cwd,
            branch_name,
            expected_remote_sha=expected_remote_sha,
        )

    def resolve_target_branch_sha(self, target_branch: str) -> str:
        return self.git_ops.resolve_target_branch_sha(target_branch)

    def resolve_live_pr_head_sha(self, branch_name: str, pr: PullRequestInfo) -> str | None:
        return self.git_ops.resolve_live_pr_head_sha(branch_name, pr)

    def safe_get_pull_request(
        self,
        *,
        branch_name: str,
        pr_number: int | None = None,
        spec_id: str | None = None,
        run_id: str | None = None,
    ) -> PullRequestInfo | None:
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

    def fetch_remote_ci_log(self, pr: PullRequestInfo, *, fallback_head_sha: str) -> str:
        return fetch_remote_ci_log(self.host, pr, fallback_head_sha=fallback_head_sha)

    def is_pr_ready_to_merge(self, target_branch: str, pr: PullRequestInfo) -> bool:
        return is_pr_ready_to_merge(self.config, target_branch, pr)

    def resolve_merge_strategy(self, spec: SpecContract) -> MergeStrategy:
        return resolve_merge_strategy(self.config, spec)

    def resolve_verify_cmd(self, spec: SpecContract, *, stage: str) -> str:
        return resolve_verify_cmd(self.config, spec, stage=stage)

    def resolve_verify_profile(self, spec: SpecContract, *, stage: str) -> str:
        return (
            "sha256:"
            + hashlib.sha256(self.resolve_verify_cmd(spec, stage=stage).encode()).hexdigest()
        )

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
                    )
                    peer_cache[member.runner_kind] = runner
                elif member.runner_kind == RunnerKind.ANTIGRAVITY.value:
                    runner = AntigravityRunner(
                        model=None,
                        effort=None,
                        review_timeout_sec=self.config.review_timeout_sec,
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
            self.resolve_verify_profile(spec, stage=stage),
            self.resolve_review_profile(spec=spec, stage=stage),
            self.config.review_policy.model_dump(mode="json"),
            self.config.protected_paths,
            self.boundary_policy_digest(),
            grant_digest,
            active_plan.plan_digest(),
        ]
        return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()

    def active_spec_target_rel_path(self, spec: SpecContract) -> str:
        """Return target-repo-relative path of `spec.md` if it belongs to `repo_root`, else `""`."""
        try:
            spec_path = self.spec_store.resolve_spec_path(spec).resolve()
            target_root = self.repo_root.resolve()
            if spec_path.is_relative_to(target_root):
                return spec_path.relative_to(target_root).as_posix()
        except Exception:
            return ""
        return ""

    def check_path_boundaries(
        self,
        worktree_path: Path,
        base_sha: str,
        spec: SpecContract,
        *,
        grant: BoundaryApprovalGrant | None = None,
        spec_sha: str | None = None,
        active_spec: SpecContract | None = None,
    ) -> PathBoundaryCheck:
        """Invoke `sandbox.check_path_boundaries` forwarding `active_spec_rel` when supported."""
        fn = self.sandbox.check_path_boundaries
        kwargs: dict[str, Any] = {}
        try:
            params = inspect.signature(fn).parameters
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if "grant" in params or has_varkw:
                kwargs["grant"] = grant
            if "spec_sha" in params or has_varkw:
                kwargs["spec_sha"] = spec_sha
            if "active_spec_rel" in params or has_varkw:
                kwargs["active_spec_rel"] = self.active_spec_target_rel_path(active_spec or spec)
        except (TypeError, ValueError):
            kwargs = {"grant": grant, "spec_sha": spec_sha}
        return fn(worktree_path, base_sha, spec, **kwargs)

    def approval_error(
        self,
        spec: SpecContract,
        run: RunRecord,
        *,
        target_sha: str | None = None,
    ) -> str | None:
        current = self.spec_store.get_spec(spec.id)
        if (
            current.archived
            or current.status != SpecStatus.READY
            or (current.spec_review and not current.spec_approved)
        ):
            return "Spec is no longer eligible for approval"
        if not self.store.verification_matches(
            run.id,
            self.verification_fingerprint(
                current, run.head_sha, boundary_approval=run.boundary_approval
            ),
        ):
            return "Missing or changed verification evidence, retry to review the current Spec"
        if current.is_promotion and run.boundary_approval is not None:
            grant = run.boundary_approval
            if not run.base_sha or not run.head_sha:
                return (
                    "Promotion boundary approval is missing base/head commit evidence; "
                    "retry to re-audit."
                )
            if (
                grant.base_sha != run.base_sha
                or grant.policy_digest != self.boundary_policy_digest()
            ):
                return (
                    "Promotion boundary approval no longer matches run base or boundary policy; "
                    "retry to re-audit."
                )
            from forgecruise.engine._promotion_ops import (
                compute_promotion_envelope_and_digest_for_runtime,
            )

            live_target_sha = (
                target_sha.strip().lower()
                if target_sha is not None and target_sha.strip()
                else self.resolve_target_branch_sha(current.target_branch).strip().lower()
            )
            if not (target_sha and target_sha.strip()):
                try:
                    self.git_ops.verify_remote_target(current.target_branch, live_target_sha)
                except WorkspaceError:
                    return "Promotion approval is stale or the remote target could not be verified."
            _unpromoted, _envelope_spec, live_promo_digest = (
                compute_promotion_envelope_and_digest_for_runtime(
                    self,
                    current,
                    source_sha=run.head_sha.strip().lower(),
                    target_sha=live_target_sha,
                    audit_base_sha=run.base_sha,
                )
            )
            if grant.spec_sha != live_promo_digest:
                return (
                    "Promotion boundary approval is stale (target branch or member envelope "
                    "changed since approval); retry to re-audit."
                )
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
    ) -> None:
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
        self.handoff_channel.publish_envelope(env, execution_id=run.id)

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
        self.store.append_event(
            "run.phase_changed",
            f"Run {run.id} ({run.spec_id}) entered phase {phase.value}.",
            spec_id=run.spec_id,
            run_id=run.id,
            payload={"phase": phase.value},
        )
        return updated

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
    ) -> TimelineStep:
        now = utc_now_iso()
        return self.store.add_step(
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
            )
        )

    def finish_step(
        self,
        step: TimelineStep,
        status: StepStatus,
        summary: str,
        *,
        duration_ms: int | None = None,
        output_excerpt: str | None = None,
        lessons_injected: list[str] | None = None,
    ) -> TimelineStep:
        updates: dict[str, object] = {
            "status": status,
            "summary": summary,
            "finished_at": utc_now_iso(),
        }
        for key, val in (
            ("duration_ms", duration_ms),
            ("output_excerpt", output_excerpt),
            ("lessons_injected", lessons_injected),
        ):
            if val is not None:
                updates[key] = val
        return self.store.update_step(step.model_copy(update=updates))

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
        updates: dict[str, Any] = {
            "phase": RunPhase.NEEDS_HUMAN,
            "needs_human_gate": gate,
            "status_reason": reason,
            "suggested_cli": suggested_cli,
            "had_human_intervention": True,
        }
        if boundary_check is not None:
            updates["boundary_check"] = boundary_check
        paused = self.store.update_run(run.model_copy(update=updates))
        self.safe_report_worktree_status(
            paused.worktree_path, status="needs_human", comment=reason, needs_attention=True
        )
        if handoff_stage is not None and self.handoff_enabled():
            with contextlib.suppress(HandoffError):
                self.publish_handoff_state(
                    spec=spec,
                    run=paused,
                    stage=handoff_stage,
                    state=HandoffState.NEEDS_HUMAN,
                    gate=gate,
                    reason=reason,
                    error_excerpt=error_excerpt or reason,
                )
        self.sync_specs()
        event_payload: dict[str, Any] = {
            "gate": gate.value,
            "suggested_cli": suggested_cli,
            "pause_revision": paused.pause_revision,
        }
        if extra_event_payload:
            event_payload.update(extra_event_payload)
        self.store.append_event(
            "run.needs_human",
            reason,
            spec_id=spec.id,
            run_id=run.id,
            payload=event_payload,
        )
        return paused

    def pause_cb(
        self,
        spec: SpecContract,
        run: RunRecord,
        reason: str,
        *,
        handoff_stage: HandoffStage | None = None,
        error_excerpt: str = "",
    ) -> RunRecord:
        return self.pause_needs_human(
            spec=spec,
            run=run,
            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
            reason=reason,
            suggested_cli=self.build_retry_cli(spec.id),
            handoff_stage=handoff_stage,
            error_excerpt=_excerpt(error_excerpt or reason),
        )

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
        interrupted_stage: str | None = None,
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

        safe_project_flag = _sanitize_cli_project_flag(self.cli_flag)
        if eff_check.waivable and run.head_sha and _FULL_HEX_SHA_RE.fullmatch(run.head_sha.strip()):
            suggested_cli = (
                f"forgecruise run approve-boundary {shlex.quote(spec.id)} "
                f"--run-id {shlex.quote(run.id)} "
                f"--sha {shlex.quote(run.head_sha.strip())}{safe_project_flag}"
            )
        else:
            suggested_cli = self.build_retry_cli(spec.id)

        extra_payload: dict[str, Any] = {
            "spec_sha": spec_sha or compute_spec_sha(spec),
            "policy_digest": self.boundary_policy_digest(),
            "base_sha": run.base_sha,
            "head_sha": run.head_sha,
            "waivable": eff_check.waivable,
            "worktree_path": run.worktree_path,
            "interrupted_stage": interrupted_stage,
            "nonwaivable_reasons": [r.value for r in eff_check.nonwaivable_reasons],
            "handoff_mode": self.config.handoff_mode.value,
            "handoff_enabled": self.handoff_enabled(),
            "executor_host": (run.executor_host or self.config.resolved_host_id()),
        }
        if spec.is_promotion and spec.promote_from:
            remote_proc = self.run_target_git(
                ["rev-parse", "--verify", f"refs/remotes/origin/{spec.promote_from}"],
                check=False,
            )
            if remote_proc.returncode == 0 and remote_proc.stdout.strip():
                extra_payload["promote_from_remote_sha"] = remote_proc.stdout.strip().lower()
        elif run.branch_name:
            remote_branch_proc = self.run_target_git(
                ["rev-parse", "--verify", f"refs/remotes/origin/{run.branch_name}"],
                check=False,
            )
            if remote_branch_proc.returncode == 0 and remote_branch_proc.stdout.strip():
                extra_payload["paused_remote_branch_sha"] = (
                    remote_branch_proc.stdout.strip().lower()
                )
            from forgecruise.engine._pr_guard import validate_pr_branch_identity

            paused_pr = self.safe_get_pull_request(
                branch_name=run.branch_name,
                pr_number=run.pr_number,
                spec_id=spec.id,
                run_id=run.id,
            )
            if (
                paused_pr is not None
                and paused_pr.state == PullRequestState.OPEN
                and validate_pr_branch_identity(spec, run.branch_name, paused_pr) is None
                and paused_pr.head_sha
                and paused_pr.head_sha.strip()
            ):
                extra_payload["paused_pr_head_sha"] = paused_pr.head_sha.strip().lower()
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
