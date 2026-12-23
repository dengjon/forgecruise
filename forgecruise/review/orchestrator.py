"""Zero-lessons read-only three-layer convergent ReviewOrchestrator."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from forgecruise.config import ReviewPolicyConfig
from forgecruise.models import (
    CommandExecutionResult,
    DiffShard,
    FindingDisposition,
    FindingVerificationVerdict,
    PocGateMode,
    PocProposal,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    ReviewScopePolicy,
    SpecContract,
)
from forgecruise.ports import AgentRunner, WorkspaceSandbox
from forgecruise.review.poc import (
    apply_poc_outcome,
    resolve_poc_test_command,
    select_poc_eligible_findings,
)
from forgecruise.review.scope import (
    build_issue_ledger,
    enforce_evidence_requirement,
    enforce_frozen_delta_scope,
)
from forgecruise.review.sharding import (
    merge_and_dedupe_shard_findings,
    partition_diff_shards,
    split_unified_diff_by_file,
)
from forgecruise.review.skeptic import apply_skeptic_verdicts
from forgecruise.runners.mock import MockRunner
from forgecruise.workspace import WorkspaceError


class ReadOnlyReviewViolationError(RuntimeError):
    """Raised when an independent review invocation mutates the isolated worktree."""


class ReviewOrchestrator:
    """Composable control-plane orchestrator for epistemically isolated, convergent reviews."""

    def __init__(
        self,
        *,
        sandbox: WorkspaceSandbox,
        runner: AgentRunner,
        skeptic_verifier_runner: AgentRunner | None = None,
        policy: ReviewPolicyConfig | None = None,
        review_timeout_sec: int | None = None,
        agent_call_semaphore: threading.Semaphore | None = None,
    ) -> None:
        self.sandbox = sandbox
        self.runner = runner
        self.skeptic_verifier_runner = skeptic_verifier_runner
        self.policy = policy or ReviewPolicyConfig()
        self.review_timeout_sec = review_timeout_sec
        self.agent_call_semaphore = agent_call_semaphore

    def _invoke_review(self, runner: AgentRunner, request: ReviewRequest) -> ReviewResult:
        """Invoke `runner.run_review` bounded by `agent_call_semaphore` when configured."""
        if self.agent_call_semaphore is None:
            return runner.run_review(request)
        with self.agent_call_semaphore:
            return runner.run_review(request)

    def _select_skeptic_candidates(
        self,
        findings: list[ReviewFinding],
        *,
        policy: ReviewPolicyConfig,
        verifier_runner: AgentRunner,
    ) -> list[ReviewFinding]:
        mode = policy.skeptic_verifier_mode
        if mode == "off":
            return []
        if mode == "auto":
            if isinstance(verifier_runner, MockRunner):
                return []
            return [item for item in findings if item.severity.blocks_merge]
        if mode == "blocking_only":
            return [item for item in findings if item.severity.blocks_merge]
        # mode == "all"
        return [item for item in findings if item.disposition == FindingDisposition.ACTIVE]

    def execute_review(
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
        policy: ReviewPolicyConfig | None = None,
    ) -> ReviewResult:
        """Execute a strictly 0-Lessons review round with read-only worktree verification."""
        active_policy = policy or self.policy
        ledger = build_issue_ledger(prior_findings or [])
        use_delta = (
            round_num >= 1
            and active_policy.scope_policy == ReviewScopePolicy.FROZEN_DELTA
            and prev_head_sha is not None
        )

        review_mode = ReviewMode.FULL
        delta_diff_text = ""
        delta_changed_files: list[str] = []
        if use_delta:
            assert prev_head_sha is not None
            review_mode = ReviewMode.DELTA_VERIFY
            delta_diff_text, delta_changed_files = self.sandbox.get_diff_between(
                worktree_path, prev_head_sha, head_sha
            )

        shards: list[DiffShard] = []
        if (
            review_mode == ReviewMode.FULL
            and round_num == 0
            and active_policy.shard_large_diffs
            and len(diff_text.encode("utf-8")) > active_policy.shard_diff_threshold_bytes
        ):
            file_diffs = split_unified_diff_by_file(diff_text)
            if len(file_diffs) >= 2:
                candidate_shards = partition_diff_shards(
                    file_diffs,
                    max_shard_bytes=active_policy.shard_diff_threshold_bytes,
                    max_shards=active_policy.max_review_shards,
                )
                if len(candidate_shards) >= 2:
                    shards = candidate_shards

        before_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
        effective_review_timeout = spec.review_timeout_sec or self.review_timeout_sec
        review_exc: Exception | None = None
        raw_result: ReviewResult | None = None
        try:
            if shards:
                shard_requests = [
                    ReviewRequest(
                        run_id=run_id,
                        spec=spec,
                        worktree_path=worktree_path,
                        base_sha=base_sha,
                        head_sha=head_sha,
                        round_num=round_num,
                        diff_text=shard.diff_text,
                        changed_files=list(shard.files),
                        review_mode=ReviewMode.SHARD,
                        shard_index=shard.index,
                        shard_total=shard.total,
                        timeout_sec=effective_review_timeout,
                    )
                    for shard in shards
                ]
                max_workers = max(1, min(len(shard_requests), active_policy.max_parallel_shards))
                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    futures = [
                        executor.submit(self._invoke_review, self.runner, req)
                        for req in shard_requests
                    ]
                    shard_results = [fut.result() for fut in futures]
                raw_result = merge_and_dedupe_shard_findings(
                    shard_results, run_id=run_id, round_num=round_num
                )
            else:
                request = ReviewRequest(
                    run_id=run_id,
                    spec=spec,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    round_num=round_num,
                    diff_text=diff_text,
                    changed_files=list(changed_files),
                    review_mode=review_mode,
                    prev_head_sha=prev_head_sha if use_delta else None,
                    delta_diff_text=delta_diff_text,
                    delta_changed_files=delta_changed_files,
                    prior_findings=ledger if use_delta else [],
                    timeout_sec=effective_review_timeout,
                )
                raw_result = self._invoke_review(self.runner, request)
        except Exception as exc:
            review_exc = exc

        after_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
        if after_snapshot != before_snapshot:
            raise ReadOnlyReviewViolationError(
                f"Independent reviewer mutated read-only worktree during round {round_num} "
                f"(snapshot {before_snapshot[:12]} -> {after_snapshot[:12]})."
            ) from review_exc
        if review_exc is not None:
            raise review_exc
        assert raw_result is not None

        if use_delta:
            final_findings = enforce_frozen_delta_scope(
                raw_result.findings,
                ledger=ledger,
                delta_changed_files=delta_changed_files,
                require_evidence_trace=active_policy.require_evidence_trace,
            )
        elif active_policy.require_evidence_trace:
            final_findings = enforce_evidence_requirement(raw_result.findings)
        else:
            final_findings = list(raw_result.findings)

        total_duration_ms = raw_result.duration_ms
        log_parts: list[str] = []
        if raw_result.output_log.strip():
            log_parts.append(raw_result.output_log.strip())

        skeptic_verdicts: list[FindingVerificationVerdict] = []
        verifier_runner = self.skeptic_verifier_runner or self.runner
        skeptic_candidates = self._select_skeptic_candidates(
            final_findings,
            policy=active_policy,
            verifier_runner=verifier_runner,
        )
        if skeptic_candidates:
            skeptic_request = ReviewRequest(
                run_id=run_id,
                spec=spec,
                worktree_path=worktree_path,
                base_sha=base_sha,
                head_sha=head_sha,
                round_num=round_num,
                diff_text=diff_text,
                changed_files=list(changed_files),
                review_mode=ReviewMode.SKEPTIC_VERIFY,
                prev_head_sha=prev_head_sha if use_delta else None,
                delta_diff_text=delta_diff_text,
                delta_changed_files=delta_changed_files,
                prior_findings=skeptic_candidates,
                timeout_sec=effective_review_timeout,
            )
            skeptic_before = self.sandbox.snapshot_worktree_state(worktree_path)
            skeptic_exc: Exception | None = None
            skeptic_result: ReviewResult | None = None
            try:
                skeptic_result = self._invoke_review(verifier_runner, skeptic_request)
            except Exception as exc:
                skeptic_exc = exc

            skeptic_after = self.sandbox.snapshot_worktree_state(worktree_path)
            if skeptic_after != skeptic_before:
                raise ReadOnlyReviewViolationError(
                    f"Skeptic Verifier mutated read-only worktree during round {round_num} "
                    f"(snapshot {skeptic_before[:12]} -> {skeptic_after[:12]})."
                ) from skeptic_exc

            if skeptic_exc is not None:
                log_parts.append(
                    f"[Skeptic Verifier] Fail-safe fallback preserved original findings after "
                    f"error: {skeptic_exc}"
                )
            elif skeptic_result is not None:
                skeptic_verdicts = list(skeptic_result.verdicts)
                final_findings = apply_skeptic_verdicts(final_findings, skeptic_verdicts)
                total_duration_ms += skeptic_result.duration_ms
                skeptic_body = skeptic_result.output_log.strip() or skeptic_result.summary.strip()
                if skeptic_body:
                    log_parts.append(f"[Skeptic Verifier] {skeptic_body}")

        poc_proposals: list[PocProposal] = []
        if active_policy.poc_gate_mode != PocGateMode.OFF:
            poc_eligible = select_poc_eligible_findings(final_findings, active_policy)
            eligible_ids = {item.id for item in poc_eligible}
            if not poc_eligible:
                final_findings = [
                    item.model_copy(update={"poc_status": "skipped"})
                    if item.severity.blocks_merge
                    else item
                    for item in final_findings
                ]
            else:
                poc_request = ReviewRequest(
                    run_id=run_id,
                    spec=spec,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    round_num=round_num,
                    diff_text=diff_text,
                    changed_files=list(changed_files),
                    review_mode=ReviewMode.POC_GENERATION,
                    prev_head_sha=prev_head_sha if use_delta else None,
                    delta_diff_text=delta_diff_text,
                    delta_changed_files=delta_changed_files,
                    prior_findings=poc_eligible,
                    timeout_sec=effective_review_timeout,
                )
                poc_before = self.sandbox.snapshot_worktree_state(worktree_path)
                poc_exc: Exception | None = None
                poc_result: ReviewResult | None = None
                try:
                    poc_result = self._invoke_review(self.runner, poc_request)
                except Exception as exc:
                    poc_exc = exc

                poc_after = self.sandbox.snapshot_worktree_state(worktree_path)
                if poc_after != poc_before:
                    raise ReadOnlyReviewViolationError(
                        f"PoC generator mutated read-only worktree during round {round_num} "
                        f"(snapshot {poc_before[:12]} -> {poc_after[:12]})."
                    ) from poc_exc

                if poc_exc is not None:
                    log_parts.append(
                        f"[PoC Verification] Fail-safe fallback preserved original findings after "
                        f"error: {poc_exc}"
                    )
                elif poc_result is not None:
                    total_duration_ms += poc_result.duration_ms
                    poc_proposals = list(poc_result.poc_proposals)
                    proposal_by_id: dict[str, PocProposal] = {}
                    for prop in poc_proposals:
                        proposal_by_id.setdefault(prop.finding_id, prop)

                    sandbox_state_dir = getattr(self.sandbox, "state_dir", None)
                    resolved_state_dir = (
                        sandbox_state_dir if isinstance(sandbox_state_dir, Path) else None
                    )
                    updated_findings: list[ReviewFinding] = []
                    for finding in final_findings:
                        if finding.id not in eligible_ids:
                            if finding.severity.blocks_merge:
                                updated_findings.append(
                                    finding.model_copy(update={"poc_status": "skipped"})
                                )
                            else:
                                updated_findings.append(finding)
                            continue

                        proposal = proposal_by_id.get(finding.id)
                        if proposal is None or not proposal.repro_possible:
                            updated_findings.append(
                                apply_poc_outcome(
                                    finding,
                                    proposal=proposal,
                                    exec_result=None,
                                    inconclusive_policy=active_policy.poc_inconclusive_policy,
                                )
                            )
                            continue

                        cmd = resolve_poc_test_command(
                            proposal,
                            active_policy,
                            state_dir=resolved_state_dir,
                        )
                        exec_result: CommandExecutionResult | None = None
                        if proposal.rel_test_path and proposal.test_code.strip() and cmd:
                            try:
                                exec_result = self.sandbox.run_ephemeral_poc_test(
                                    worktree_path,
                                    head_sha,
                                    rel_test_path=proposal.rel_test_path,
                                    test_content=proposal.test_code,
                                    test_cmd=cmd,
                                    timeout_sec=active_policy.poc_timeout_sec,
                                )
                            except WorkspaceError as exc:
                                exec_result = CommandExecutionResult(
                                    command=cmd,
                                    exit_code=2,
                                    stdout="",
                                    stderr=f"PoC sandbox rejected test: {exc}",
                                    duration_ms=0,
                                )
                            total_duration_ms += exec_result.duration_ms

                        updated_findings.append(
                            apply_poc_outcome(
                                finding,
                                proposal=proposal,
                                exec_result=exec_result,
                                inconclusive_policy=active_policy.poc_inconclusive_policy,
                            )
                        )
                    final_findings = updated_findings
                    poc_confirmed = sum(
                        1 for item in final_findings if item.poc_status == "confirmed"
                    )
                    poc_refuted = sum(1 for item in final_findings if item.poc_status == "refuted")
                    poc_inconclusive = sum(
                        1 for item in final_findings if item.poc_status == "inconclusive"
                    )
                    log_parts.append(
                        f"[PoC Verification] {poc_confirmed} confirmed, {poc_refuted} refuted, "
                        f"{poc_inconclusive} inconclusive."
                    )

        final_result = raw_result.model_copy(
            update={
                "findings": final_findings,
                "verdicts": skeptic_verdicts,
                "poc_proposals": poc_proposals,
                "duration_ms": total_duration_ms,
                "output_log": "\n\n".join(log_parts),
            }
        )
        downgraded_oos = sum(
            1
            for item in final_findings
            if item.disposition == FindingDisposition.DOWNGRADED_OUT_OF_SCOPE
        )
        refuted_count = sum(
            1
            for item in final_findings
            if item.disposition == FindingDisposition.REFUTED_BY_VERIFIER
        )
        poc_refuted_count = sum(
            1 for item in final_findings if item.disposition == FindingDisposition.REFUTED_BY_POC
        )
        poc_confirmed_count = sum(
            1 for item in final_findings if item.disposition == FindingDisposition.CONFIRMED_BY_POC
        )
        if (
            downgraded_oos > 0
            or refuted_count > 0
            or poc_refuted_count > 0
            or poc_confirmed_count > 0
        ):
            notes: list[str] = []
            if downgraded_oos > 0:
                notes.append(f"{downgraded_oos} out-of-scope finding(s) downgraded")
            if refuted_count > 0:
                notes.append(f"{refuted_count} finding(s) refuted by Skeptic Verifier")
            if poc_refuted_count > 0:
                notes.append(f"{poc_refuted_count} finding(s) refuted by PoC gate")
            if poc_confirmed_count > 0:
                notes.append(f"{poc_confirmed_count} finding(s) confirmed by PoC gate")
            note_text = "; ".join(notes)
            if final_result.passed and not raw_result.passed:
                label = "Delta verification" if use_delta else "Independent review"
                summary = (
                    f"{label} passed ({note_text}). Original reviewer note: {raw_result.summary}"
                )
            else:
                summary = f"{raw_result.summary} [{note_text}]"
            final_result = final_result.model_copy(update={"summary": summary})

        return final_result
