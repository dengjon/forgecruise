"""ADE-agnostic atomic governance primitives (path check, verify, review, PR handoff)."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from forgecruise.config import PrCreationMode
from forgecruise.engine.lifecycle import _LifecycleMixin
from forgecruise.engine.types import PathBoundaryViolationError
from forgecruise.harness.evidence import build_evidence_brief
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CommandExecutionResult,
    EvidenceBrief,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    PathBoundaryCheck,
    PullRequestInfo,
    PullRequestMetadata,
    ReviewFinding,
    ReviewMode,
    ReviewResult,
    ReviewScopePolicy,
    RunPhase,
    RunRecord,
    SpecContract,
    compute_spec_sha,
)
from forgecruise.ports import AgentRunner


class _PrimitivesMixin(_LifecycleMixin):
    """Single-stage deterministic governance primitives exposed to CLI and external ADEs."""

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
