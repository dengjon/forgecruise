"""Integration branch promotion coordinator (`PromotionCoordinator`) without historical leakage."""

from __future__ import annotations

import threading

from forgecruise.engine._coding import SpecImmutabilityGuard
from forgecruise.engine._pr_guard import validate_pr_branch_identity
from forgecruise.engine._review_ops import guard_final_audit_before_land
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.engine.convergence import ConvergenceConfig, ConvergenceLoop
from forgecruise.engine.merge_queue import MergeQueue
from forgecruise.handoff import ClaimConflictError
from forgecruise.models import (
    BaseSyncStrategy,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    NeedsHumanGate,
    PathBoundaryCheck,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecStatus,
    StepKind,
    StepStatus,
    compute_spec_sha,
    utc_now_iso,
)
from forgecruise.specs import _exact_spec_id_in_text
from forgecruise.workspace import WorkspaceError


class PromotionCoordinator:
    """Drains, audits, reviews, and lands integration branch promotions via shared primitives."""

    def __init__(
        self, runtime: EngineRuntime, convergence: ConvergenceLoop, merge_queue: MergeQueue
    ) -> None:
        self.runtime = runtime
        self.convergence = convergence
        self.merge_queue = merge_queue

    def _prior_promoted_source_heads(
        self, source_branch: str, target_branch: str, all_specs: list[SpecContract]
    ) -> list[str]:
        heads: list[str] = []
        for other in all_specs:
            if (
                not other.is_promotion
                or other.promote_from != source_branch
                or other.target_branch != target_branch
                or other.status != SpecStatus.MERGED
            ):
                continue
            for run in self.runtime.store.list_runs(spec_id=other.id, phases=[RunPhase.MERGED]):
                if run.head_sha and run.head_sha not in heads:
                    heads.append(run.head_sha)
        return heads

    def _commit_exists(self, sha: str) -> bool:
        proc = self.runtime.run_target_git(["rev-parse", "--verify", f"{sha}^{{commit}}"])
        return proc.returncode == 0

    def _is_commit_ancestor(self, ancestor_sha: str, descendant_sha: str) -> bool:
        proc = self.runtime.run_target_git(
            ["merge-base", "--is-ancestor", ancestor_sha, descendant_sha], check=False
        )
        return proc.returncode == 0

    def is_promotion_drained(self, spec: SpecContract, all_specs: list[SpecContract]) -> bool:
        """Return True only when all branch members are merged AND unpromoted commits exist."""
        if not spec.promote_from:
            return False
        source_branch = spec.promote_from
        members = [
            o
            for o in all_specs
            if o.id != spec.id
            and o.target_branch == source_branch
            and o.status != SpecStatus.CLOSED
        ]
        if spec.wait_for_branch_specs and any(m.status != SpecStatus.MERGED for m in members):
            return False
        if not (
            self.runtime.sandbox.branch_exists(source_branch)
            and self.runtime.sandbox.branch_exists(spec.target_branch)
        ):
            return False
        try:
            _m, _c, commits_ahead = self.runtime.sandbox.check_branch_mergeability(
                source_branch, spec.target_branch
            )
        except WorkspaceError:
            return False
        if commits_ahead <= 0:
            return False
        source_sha = self.runtime.resolve_target_branch_sha(source_branch)
        prior_heads = self._prior_promoted_source_heads(
            source_branch, spec.target_branch, all_specs
        )
        return all(not self._is_commit_ancestor(source_sha, p_head) for p_head in prior_heads)

    def select_unpromoted_members(
        self, spec: SpecContract, all_specs: list[SpecContract]
    ) -> list[SpecContract]:
        """Return ONLY `MERGED` member Specs unmerged on `target..source`."""
        if not spec.promote_from:
            return []
        source_branch, target_branch = spec.promote_from, spec.target_branch
        target_sha = self.runtime.resolve_target_branch_sha(target_branch)
        source_sha = self.runtime.resolve_target_branch_sha(source_branch)
        prior_heads = self._prior_promoted_source_heads(source_branch, target_branch, all_specs)
        log_args = [
            "log",
            "--format=%s",
            source_sha,
            f"^{target_sha}",
            *(f"^{p}" for p in prior_heads if self._commit_exists(p)),
        ]
        log_proc = self.runtime.run_target_git(log_args, check=False)
        unmerged_subjects = log_proc.stdout if log_proc.returncode == 0 else ""

        candidates = sorted(
            (
                item
                for item in all_specs
                if item.id != spec.id
                and item.target_branch == source_branch
                and item.status == SpecStatus.MERGED
            ),
            key=lambda item: item.id,
        )
        unpromoted: list[SpecContract] = []
        for member in candidates:
            runs = self.runtime.store.list_runs(spec_id=member.id, phases=[RunPhase.MERGED])
            merge_sha = runs[0].merge_sha if runs else None
            if merge_sha and merge_sha != "merged":
                if self._is_commit_ancestor(merge_sha, target_sha):
                    continue
                if any(self._is_commit_ancestor(merge_sha, p_head) for p_head in prior_heads):
                    continue
                if self._is_commit_ancestor(merge_sha, source_sha):
                    unpromoted.append(member)
                continue
            if _exact_spec_id_in_text(member.id, unmerged_subjects):
                unpromoted.append(member)
        return unpromoted

    @staticmethod
    def build_promotion_envelope(
        spec: SpecContract, merged_members: list[SpecContract]
    ) -> SpecContract:
        envelope_specs = [*merged_members, spec]
        allowed = (
            []
            if merged_members and any(not m.allowed_paths for m in merged_members)
            else sorted({p for item in envelope_specs for p in item.allowed_paths})
        )
        auth_prot = sorted({p for item in envelope_specs for p in item.authorized_protected_paths})
        return spec.model_copy(
            update={"allowed_paths": allowed, "authorized_protected_paths": auth_prot}
        )

    def render_promotion_pr_body(
        self, spec: SpecContract, merged_members: list[SpecContract]
    ) -> str:
        header = (
            f"Consolidated Promotion Pull Request for **{spec.id}**: "
            f"`{spec.promote_from}` -> `{spec.target_branch}`."
        )
        if not merged_members:
            return (
                f"{header}\n\n_No merged member Specs recorded; "
                f"promoting commits directly from `{spec.promote_from}`._"
            )
        hdr = f"{header}\n\n### Included Specs ({len(merged_members)})\n\n"
        lines = [
            hdr + "| Spec | Title | Owner | Sub-PR | Merge SHA |\n| --- | --- | --- | --- | --- |"
        ]
        for member in merged_members:
            runs = self.runtime.store.list_runs(spec_id=member.id, phases=[RunPhase.MERGED])
            m_run = runs[0] if runs else self.runtime.store.get_latest_run_for_spec(member.id)
            sub_pr = f"#{m_run.pr_number}" if m_run and m_run.pr_number is not None else "-"
            sha = f"`{m_run.merge_sha[:8]}`" if m_run and m_run.merge_sha else "-"
            title = member.title.replace("|", "\\|")
            lines.append(f"| `{member.id}` | {title} | {member.owner or '-'} | {sub_pr} | {sha} |")
        return "\n".join(lines)

    def execute_promotion(
        self,
        spec: SpecContract,
        *,
        claimed_run: RunRecord | None = None,
        stop_event: threading.Event | None = None,
    ) -> RunRecord:
        if not spec.promote_from:
            raise ValueError(f"Spec {spec.id} is not a Promotion Spec (promote_from is unset)")

        source_branch, target_branch = spec.promote_from, spec.target_branch
        guard = SpecImmutabilityGuard(self.runtime.spec_store, spec)
        max_rounds = (
            self.runtime.config.max_autofix_rounds if self.runtime.config.promotion_autofix else 0
        )
        host_id = self.runtime.config.resolved_host_id()
        h_stage = HandoffStage.CONVERGE

        if self.runtime.handoff_enabled():
            assert self.runtime.handoff_channel is not None
            claim = HandoffEnvelope(
                project_id=self.runtime.project_id,
                spec_id=spec.id,
                spec_sha=compute_spec_sha(spec),
                owner=spec.owner,
                executor_host=host_id,
                stage=HandoffStage.CONVERGE,
                state=HandoffState.CONVERGING,
                branch_name=source_branch,
            )
            try:
                exec_id = claimed_run.id if claimed_run is not None else None
                self.runtime.handoff_channel.claim_spec(
                    claim, allow_same_host_reclaim=True, execution_id=exec_id
                )
            except ClaimConflictError:
                if claimed_run is not None:
                    upd = {
                        "phase": RunPhase.ABORTED,
                        "status_reason": "Skipped promotion due to concurrent fc/state claim.",
                        "finished_at": utc_now_iso(),
                    }
                    self.runtime.store.update_run(claimed_run.model_copy(update=upd))
                raise

        self.runtime.fetch_target_origin()
        if self.runtime.handoff_enabled():
            self.runtime.sync_local_target_branch_from_origin(target_branch)

        if claimed_run is not None:
            run = claimed_run
        else:
            self.runtime.sync_specs()
            run = RunRecord(
                id=self.runtime.store.next_run_id(),
                spec_id=spec.id,
                phase=RunPhase.VERIFYING,
                stage=RunStage.CONVERGE,
                branch_name=source_branch,
                target_branch=target_branch,
                max_autofix_rounds=max_rounds,
                executor_host=host_id,
                lessons_used=[],
            )
            self.runtime.store.create_run(run)
            msg = (
                f"Started promotion run {run.id} for {spec.id} "
                f"({source_branch} -> {target_branch})."
            )
            payload = {"branch": source_branch, "target_branch": target_branch, "promotion": True}
            self.runtime.store.append_event(
                "run.started", msg, spec_id=spec.id, run_id=run.id, payload=payload
            )

        try:
            mergeable, conflicts, ahead = self.runtime.sandbox.check_branch_mergeability(
                source_branch, target_branch
            )
        except WorkspaceError as exc:
            return self.runtime.pause_cb(spec, run, str(exc), handoff_stage=h_stage)

        if ahead == 0:
            msg = (
                f"Promotion branch {source_branch!r} has 0 commits ahead of "
                f"{target_branch!r}; nothing to promote."
            )
            return self.runtime.pause_cb(spec, run, msg, handoff_stage=h_stage)
        if not mergeable:
            files = ", ".join(conflicts) if conflicts else "(unresolved conflicts)"
            msg = (
                f"Promotion branch {source_branch!r} has merge conflicts with "
                f"{target_branch!r} in: {files}"
            )
            self.runtime.record_step(run.id, 0, StepKind.PR_SYNC, StepStatus.FAILED, msg)
            return self.runtime.pause_cb(spec, run, msg, handoff_stage=h_stage)

        try:
            wt_path, merge_base_sha, head_sha = self.runtime.sandbox.prepare_promotion_worktree(
                spec.id, source_branch, target_branch
            )
        except WorkspaceError as exc:
            return self.runtime.pause_cb(spec, run, str(exc), handoff_stage=h_stage)

        meta = self.runtime.safe_get_worktree_metadata(wt_path)
        run = self.runtime.store.update_run(
            run.model_copy(
                update={
                    "worktree_path": str(wt_path),
                    "base_sha": merge_base_sha,
                    "head_sha": head_sha,
                    "ade_provider": meta.get("ade_provider") or run.ade_provider,
                    "ade_workspace_ref": meta.get("ade_workspace_ref") or run.ade_workspace_ref,
                    "coding_session_ref": meta.get("ade_session_ref") or run.coding_session_ref,
                }
            )
        )
        self.runtime.safe_report_worktree_status(
            wt_path, status="in_progress", comment=f"Promotion started for {spec.id}."
        )

        all_specs = self.runtime.spec_store.list_specs(include_archived=True)
        unpromoted = self.select_unpromoted_members(spec, all_specs)
        envelope_spec = self.build_promotion_envelope(spec, unpromoted)
        lessons = self.runtime.lesson_provider(envelope_spec)
        pr_body = self.render_promotion_pr_body(spec, unpromoted)
        audit_base_sha = merge_base_sha
        for p_head in self._prior_promoted_source_heads(source_branch, target_branch, all_specs):
            if (
                p_head != head_sha
                and self._is_commit_ancestor(audit_base_sha, p_head)
                and self._is_commit_ancestor(p_head, head_sha)
            ):
                audit_base_sha = p_head

        def _merge_base_hook(
            cur_base: str, cur_head: str, cur_run: RunRecord, cur_b: PathBoundaryCheck
        ) -> tuple[bool, str, str, RunRecord, PathBoundaryCheck]:
            if spec.base_sync_strategy != BaseSyncStrategy.MERGE_BASE:
                return True, cur_base, cur_head, cur_run, cur_b
            ok, n_base, n_head = self.runtime.sandbox.merge_target_into_worktree(
                wt_path, target_branch
            )
            if not ok:
                reason = (
                    f"Failed to merge {target_branch!r} into {source_branch!r} "
                    "during base_sync_strategy=merge_base."
                )
                return (
                    False,
                    cur_base,
                    cur_head,
                    self.runtime.pause_cb(spec, cur_run, reason, handoff_stage=h_stage),
                    cur_b,
                )
            if n_head == cur_head and n_base == cur_base:
                return True, cur_base, cur_head, cur_run, cur_b
            cur_run = self.runtime.store.update_run(
                cur_run.model_copy(update={"base_sha": n_base, "head_sha": n_head})
            )
            re_b = self.runtime.sandbox.check_path_boundaries(wt_path, n_base, envelope_spec)
            cur_run = self.runtime.store.update_run(
                cur_run.model_copy(update={"changed_files": re_b.changed_files})
            )
            if not re_b.passed:
                self.runtime.record_step(
                    cur_run.id, 0, StepKind.PATH_CHECK, StepStatus.FAILED, re_b.reason
                )
                paused = self.runtime.pause_path(spec, cur_run, re_b.reason, handoff_stage=h_stage)
                return False, n_base, n_head, paused, re_b
            return True, n_base, n_head, cur_run, re_b

        verify_cmd = self.runtime.resolve_verify_cmd(spec, stage="converge")
        conv_cfg = ConvergenceConfig(
            stage="converge",
            handoff_stage=h_stage,
            max_autofix_rounds=max_rounds,
            verify_cmd=verify_cmd,
            coding_runner=self.runtime.converge_runner,
            review_runner=self.runtime.converge_review_runner,
            sync_pr=True,
            check_remote_ci=True,
            force_push=False,
            commit_round0=False,
            skip_review=not spec.integration_review,
            verify_with_trial_merge=(spec.base_sync_strategy == BaseSyncStrategy.TRIAL_MERGE),
            allow_autofix=self.runtime.config.promotion_autofix,
            post_review_comments=True,
            pr_body=pr_body,
            review_label="Holistic Promotion Review",
            commit_scope="promotion",
        )
        outcome = self.convergence.run(
            spec=spec,
            run=run,
            worktree_path=wt_path,
            base_sha=audit_base_sha,
            cfg=conv_cfg,
            active_lessons=lessons,
            immutability_guard=guard,
            boundary_spec=envelope_spec,
            pre_commit_hook=_merge_base_hook,
            stop_event=stop_event,
        )
        if not outcome.passed:
            return outcome.run
        if outcome.external_merge_pr is not None:
            return self.merge_queue.record_external_merge(
                spec, outcome.run, outcome.external_merge_pr
            )

        assert outcome.pr is not None
        if identity_error := validate_pr_branch_identity(spec, outcome.run.branch_name, outcome.pr):
            return self.runtime.pause_cb(
                spec, outcome.run, identity_error, handoff_stage=HandoffStage.CONVERGE
            )
        head = outcome.run.head_sha
        head_lag = bool(head and outcome.pr.head_sha and outcome.pr.head_sha != head)
        if head_lag or not self.runtime.is_pr_ready_to_merge(target_branch, outcome.pr):
            is_prot = self.runtime.config.is_protected_branch(target_branch)
            reason = (
                f"All promotion checks and holistic review passed; awaiting human PR "
                f"approval on protected branch {target_branch!r} (PR #{outcome.pr.number})."
                if is_prot
                else f"Waiting for CI checks to pass on {target_branch!r} "
                f"(PR #{outcome.pr.number}, checks={outcome.pr.checks_status.value})."
            )
            cli = (
                f"forgecruise pr approve {spec.id}{self.runtime.cli_flag}"
                if is_prot
                else f"forgecruise run once --spec {spec.id}{self.runtime.cli_flag}"
            )
            return self.runtime.pause_needs_human(
                spec=spec,
                run=outcome.run,
                gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
                reason=reason,
                suggested_cli=cli,
                handoff_stage=h_stage,
            )
        if paused := guard_final_audit_before_land(
            self.runtime, spec, outcome.run, outcome.pr.number, h_stage
        ):
            return paused
        land_base = merge_base_sha if outcome.base_sha == audit_base_sha else outcome.base_sha
        return self.merge_queue.land(
            spec,
            outcome.run,
            outcome.pr,
            worktree_path=wt_path,
            base_sha=land_base,
            verify_cmd=verify_cmd,
            allow_drift_autofix=False,
            round_num=outcome.round_num,
            handoff_stage=h_stage,
            stop_event=stop_event,
        ).run
