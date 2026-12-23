"""Base WorkflowEngine state, target Git helpers, PR body rendering, and handoff plumbing."""

from __future__ import annotations

import contextlib
import shutil
import subprocess
import threading
from pathlib import Path

from forgecruise.config import (
    HandoffMode,
    ProjectConfig,
)
from forgecruise.engine.types import LessonProvider
from forgecruise.handoff import (
    ControlPlaneSyncer,
    GitStateChannel,
    HandoffError,
    _git_subprocess_env,
)
from forgecruise.harness.evidence import render_evidence_brief_markdown
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CheckStatus,
    EvidenceBrief,
    FileDiffStat,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    MergeStrategy,
    NeedsHumanGate,
    PullRequestInfo,
    PullRequestMetadata,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecStatus,
    StructuralDiff,
    compute_spec_sha,
    render_pr_metadata_comment,
)
from forgecruise.ports import AgentRunner, GitHostAdapter, WorkspaceSandbox
from forgecruise.review import ReviewOrchestrator
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitRepoLocks, GitWorktreeSandbox, WorkspaceError


class _WorkflowEngineBase:
    """Shared configuration, storage, Git/handoff plumbing, and PR/promotion helpers."""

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
        structural_diff: StructuralDiff | None = None,
    ) -> str:
        sections = [
            f"Autonomous Pull Request for **{spec.id}** (`{spec.kind.value}`).",
            f"Target branch: `{spec.target_branch}`",
        ]
        if brief is not None:
            brief_md = render_evidence_brief_markdown(
                brief, diff_stats, structural_diff=structural_diff
            )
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
        structural_diff: StructuralDiff | None = None,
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
                brief_md = render_evidence_brief_markdown(
                    brief, diff_stats, structural_diff=structural_diff
                )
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
            brief_md = render_evidence_brief_markdown(
                brief, diff_stats, structural_diff=structural_diff
            )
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
