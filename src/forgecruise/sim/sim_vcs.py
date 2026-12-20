"""First-class SimVCSProvider implementing M6 8-method contract with full fault injection."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from forgecruise.canonical import sha256_canonical
from forgecruise.models import (
    Candidate,
    CapabilityStatus,
    MergeIntent,
    MergeTier,
    NormalizedVCSEvent,
    Project,
    Run,
    VCSApproval,
    VCSCapabilities,
    VCSCheck,
    VCSSnapshot,
)
from forgecruise.ports import EnqueueResult, LookupResult, PublishCandidateResult


@dataclass
class _RemotePR:
    change_id: str
    branch_name: str
    head_sha: str
    target_branch: str
    base_sha: str
    expected_merge_tree_sha: str
    approvals: list[VCSApproval] = field(default_factory=list)
    checks: list[VCSCheck] = field(default_factory=list)
    merged: bool = False
    merge_commit_sha: str | None = None
    actual_merge_tree_sha: str | None = None


class SimVCSProvider:
    """In-memory deterministic VCS double supporting C01–C06 fault injection."""

    provider_name: str = "sim-vcs"

    def __init__(
        self,
        *,
        initial_base_sha: str = "base000000000000000000000000000000000001",
        strict_protection: bool = True,
    ) -> None:
        self._branch_heads: dict[str, str] = {"main": initial_base_sha, "master": initial_base_sha}
        self._strict_protection = strict_protection
        self._prs: dict[str, _RemotePR] = {}
        self._publish_by_key: dict[str, PublishCandidateResult] = {}
        self._enqueue_by_key: dict[str, EnqueueResult] = {}
        self._intent_outcomes: dict[str, LookupResult] = {}
        self._seen_deliveries: set[str] = set()
        self._pr_counter = 0

        # Fault-injection knobs
        self.next_enqueue_mode: str = (
            "confirmed"  # confirmed | pending_202 | unknown | rejected | crash_after_merge
        )
        self.corrupt_merge_tree: bool = False
        self.approval_dismissed: bool = False
        self.required_check_pending: bool = False

        # Telemetry for strict invariant assertions
        self.publish_calls: list[str] = []
        self.enqueue_calls: list[str] = []
        self.merge_executions: list[str] = []
        self.summary_calls: list[str] = []

    def set_strict_protection(self, enabled: bool) -> None:
        self._strict_protection = enabled

    def push_target_branch(self, target_branch: str, new_sha: str | None = None) -> str:
        """Simulate a concurrent push advancing the target branch baseline (C02)."""
        current = self._branch_heads.get(target_branch, "base0")
        updated = new_sha or sha256_canonical({"branch": target_branch, "prev": current})[7:47]
        self._branch_heads[target_branch] = updated
        return updated

    def current_base_sha(self, target_branch: str) -> str:
        return self._branch_heads.setdefault(
            target_branch, "base000000000000000000000000000000000001"
        )

    def complete_async_merge(
        self,
        intent_id: str,
        *,
        actual_tree_sha: str | None = None,
        merge_commit_sha: str | None = None,
    ) -> None:
        """Simulate remote completion of a pending 202 or guided manual merge."""
        prev = self._intent_outcomes.get(intent_id)
        commit = merge_commit_sha or sha256_canonical({"merged": intent_id})[7:47]
        tree = actual_tree_sha or (prev.actual_merge_tree_sha if prev else None)
        self._intent_outcomes[intent_id] = LookupResult(
            status="merged",
            remote_handle=f"remote-{intent_id}",
            merge_commit_sha=commit,
            actual_merge_tree_sha=tree,
        )
        if intent_id not in self.merge_executions:
            self.merge_executions.append(intent_id)

    def fail_async_merge(self, intent_id: str, reason: str = "not_executed") -> None:
        self._intent_outcomes[intent_id] = LookupResult(
            status="not_executed",
            remote_handle=f"remote-{intent_id}",
            reason=reason,
        )

    def set_lookup_unknown(self, intent_id: str, reason: str = "timeout_unknown") -> None:
        self._intent_outcomes[intent_id] = LookupResult(
            status="unknown",
            remote_handle=f"remote-{intent_id}",
            reason=reason,
        )

    # -- M6 8-method contract --

    def capabilities(self, project: Project, target_branch: str) -> VCSCapabilities:
        if self._strict_protection:
            return VCSCapabilities(
                provider=self.provider_name,
                repository_id=project.project_id,
                polling=CapabilityStatus.SUPPORTED,
                webhooks=CapabilityStatus.SUPPORTED,
                approvals_visibility=CapabilityStatus.SUPPORTED,
                required_checks_enforced=CapabilityStatus.SUPPORTED,
                require_up_to_date=CapabilityStatus.SUPPORTED,
                merge_queue=CapabilityStatus.UNSUPPORTED,
                conditional_update=CapabilityStatus.SUPPORTED,
                merge_tier=MergeTier.PROTECTED_AUTO_MERGE,
                evidence=f"branch={target_branch};up_to_date=true;required_checks=true",
            )
        return VCSCapabilities(
            provider=self.provider_name,
            repository_id=project.project_id,
            polling=CapabilityStatus.SUPPORTED,
            webhooks=CapabilityStatus.UNSUPPORTED,
            approvals_visibility=CapabilityStatus.SUPPORTED,
            required_checks_enforced=CapabilityStatus.UNSUPPORTED,
            require_up_to_date=CapabilityStatus.UNSUPPORTED,
            merge_queue=CapabilityStatus.UNSUPPORTED,
            conditional_update=CapabilityStatus.UNSUPPORTED,
            merge_tier=MergeTier.GUIDED_MANUAL_MERGE,
            evidence=f"branch={target_branch};up_to_date=false",
        )

    def publish_candidate(
        self,
        *,
        idempotency_key: str,
        project: Project,
        run: Run,
        candidate: Candidate,
        patch_bytes: bytes,
    ) -> PublishCandidateResult:
        del project, patch_bytes
        if idempotency_key in self._publish_by_key:
            return self._publish_by_key[idempotency_key]
        self.publish_calls.append(idempotency_key)
        self._pr_counter += 1
        change_id = f"PR-{self._pr_counter}"
        base_sha = self.current_base_sha(run.target_branch)
        pr = _RemotePR(
            change_id=change_id,
            branch_name=candidate.branch_name,
            head_sha=candidate.head_sha,
            target_branch=run.target_branch,
            base_sha=base_sha,
            expected_merge_tree_sha=candidate.local_merge_tree_sha,
            approvals=[
                VCSApproval(
                    reviewer="native-reviewer",
                    state="dismissed" if self.approval_dismissed else "approved",
                    commit_sha=candidate.head_sha,
                )
            ],
            checks=[
                VCSCheck(
                    name="ci/verify",
                    issuer="sim-ci",
                    commit_sha=candidate.head_sha,
                    status="pending" if self.required_check_pending else "passed",
                    required=True,
                )
            ],
        )
        self._prs[change_id] = pr
        res = PublishCandidateResult(
            change_id=change_id,
            branch_name=candidate.branch_name,
            head_sha=candidate.head_sha,
            base_sha=base_sha,
            remote_merge_tree_sha=candidate.local_merge_tree_sha,
        )
        self._publish_by_key[idempotency_key] = res
        return res

    def publish_summary(
        self,
        *,
        project: Project,
        change_id: str,
        summary_markdown: str,
    ) -> bool:
        del project, summary_markdown
        self.summary_calls.append(change_id)
        return True

    def normalize(self, raw_event: dict[str, Any]) -> NormalizedVCSEvent:
        delivery = str(raw_event.get("delivery", "unknown"))
        self._seen_deliveries.add(delivery)
        return NormalizedVCSEvent(
            kind=str(raw_event.get("kind", "ChangeUpdated")),
            provider=self.provider_name,
            repository=str(raw_event.get("repository", "")),
            change=str(raw_event.get("change", "")),
            delivery=delivery,
            head=str(raw_event.get("head", "")),
            base=str(raw_event.get("base", "")),
            action=str(raw_event.get("action", "")),
            raw=dict(raw_event),
        )

    def read_snapshot(
        self,
        project: Project,
        target_branch: str,
        change_id: str | None = None,
    ) -> VCSSnapshot:
        del project
        base_sha = self.current_base_sha(target_branch)
        if change_id and change_id in self._prs:
            pr = self._prs[change_id]
            approvals = [
                VCSApproval(
                    reviewer="native-reviewer",
                    state="dismissed" if self.approval_dismissed else "approved",
                    commit_sha=pr.head_sha,
                )
            ]
            checks = [
                VCSCheck(
                    name="ci/verify",
                    issuer="sim-ci",
                    commit_sha=pr.head_sha,
                    status="pending" if self.required_check_pending else "passed",
                    required=True,
                )
            ]
            return VCSSnapshot(
                change_id=pr.change_id,
                branch_name=pr.branch_name,
                head_sha=pr.head_sha,
                target_branch=target_branch,
                base_sha=base_sha,
                approvals=approvals,
                checks=checks,
                remote_merge_tree_sha=pr.expected_merge_tree_sha,
                merged=pr.merged,
                merge_commit_sha=pr.merge_commit_sha,
                mergeable=(base_sha == pr.base_sha),
            )
        return VCSSnapshot(
            change_id=change_id or "",
            branch_name="",
            head_sha="",
            target_branch=target_branch,
            base_sha=base_sha,
        )

    def enqueue(
        self,
        *,
        idempotency_key: str,
        project: Project,
        intent: MergeIntent,
        merge_tier: MergeTier,
    ) -> EnqueueResult:
        del project, merge_tier
        if idempotency_key in self._enqueue_by_key:
            return self._enqueue_by_key[idempotency_key]
        self.enqueue_calls.append(idempotency_key)

        current_base = self.current_base_sha(intent.target_branch)
        if current_base != intent.expected_base_sha:
            res = EnqueueResult(
                status="rejected",
                remote_handle=f"remote-{intent.intent_id}",
                reason=f"base_sha_moved:{current_base}",
            )
            self._intent_outcomes[intent.intent_id] = LookupResult(
                status="not_executed",
                remote_handle=res.remote_handle,
                current_base_sha=current_base,
                reason=res.reason,
            )
            self._enqueue_by_key[idempotency_key] = res
            return res

        mode = self.next_enqueue_mode
        handle = f"remote-{intent.intent_id}"
        if mode == "pending_202":
            res = EnqueueResult(status="pending_202", remote_handle=handle, reason="async_202")
            self._intent_outcomes[intent.intent_id] = LookupResult(
                status="pending",
                remote_handle=handle,
                actual_merge_tree_sha=intent.expected_merge_tree_sha,
                reason="async_202",
            )
        elif mode == "crash_after_merge":
            # Remote actually merged, but client observes unknown/timeout crash!
            commit_sha = sha256_canonical(
                {"merge": intent.intent_id, "head": intent.expected_head_sha}
            )[7:47]
            actual_tree = (
                "corrupted_tree_sha_000000000000000000000"
                if self.corrupt_merge_tree
                else intent.expected_merge_tree_sha
            )
            self._branch_heads[intent.target_branch] = commit_sha
            self.merge_executions.append(intent.intent_id)
            self._intent_outcomes[intent.intent_id] = LookupResult(
                status="merged",
                remote_handle=handle,
                merge_commit_sha=commit_sha,
                actual_merge_tree_sha=actual_tree,
                current_base_sha=commit_sha,
            )
            res = EnqueueResult(
                status="unknown", remote_handle=handle, reason="simulated_crash_after_send"
            )
        elif mode == "unknown":
            self._intent_outcomes[intent.intent_id] = LookupResult(
                status="unknown", remote_handle=handle, reason="remote_unreachable"
            )
            res = EnqueueResult(status="unknown", remote_handle=handle, reason="remote_unreachable")
        elif mode == "rejected":
            self._intent_outcomes[intent.intent_id] = LookupResult(
                status="not_executed", remote_handle=handle, reason="gate_rejected"
            )
            res = EnqueueResult(status="rejected", remote_handle=handle, reason="gate_rejected")
        else:
            commit_sha = sha256_canonical(
                {"merge": intent.intent_id, "head": intent.expected_head_sha}
            )[7:47]
            actual_tree = (
                "corrupted_tree_sha_000000000000000000000"
                if self.corrupt_merge_tree
                else intent.expected_merge_tree_sha
            )
            self._branch_heads[intent.target_branch] = commit_sha
            self.merge_executions.append(intent.intent_id)
            self._intent_outcomes[intent.intent_id] = LookupResult(
                status="merged",
                remote_handle=handle,
                merge_commit_sha=commit_sha,
                actual_merge_tree_sha=actual_tree,
                current_base_sha=commit_sha,
            )
            res = EnqueueResult(
                status="confirmed",
                remote_handle=handle,
                merge_commit_sha=commit_sha,
                actual_merge_tree_sha=actual_tree,
            )

        self._enqueue_by_key[idempotency_key] = res
        return res

    def lookup(self, *, project: Project, intent: MergeIntent) -> LookupResult:
        del project
        outcome = self._intent_outcomes.get(intent.intent_id)
        if outcome is not None:
            return outcome
        return LookupResult(
            status="pending" if intent.state.value == "ManualPending" else "not_executed",
            remote_handle=intent.remote_handle,
            current_base_sha=self.current_base_sha(intent.target_branch),
            reason="no_remote_merge_observed",
        )

    def cancel(self, *, project: Project, intent: MergeIntent) -> bool:
        del project
        outcome = self._intent_outcomes.get(intent.intent_id)
        if outcome is not None and outcome.status == "merged":
            return False
        self._intent_outcomes[intent.intent_id] = LookupResult(
            status="not_executed",
            remote_handle=intent.remote_handle,
            reason="cancelled",
        )
        return True

    def lookup_publication(self, project, candidate, key):
        return self._publish_by_key.get(key)
