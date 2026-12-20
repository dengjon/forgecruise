"""ForgeCruise merging operations."""

from __future__ import annotations

import threading
from typing import Any

from forgecruise.errors import (
    EvidenceInvalidError,
    ForbiddenError,
    GateBlockedError,
    InfraError,
    NotFoundError,
    OptimisticLockError,
    SelfApprovalError,
    StateTransitionError,
    ValidationError,
)
from forgecruise.evidence import verify_signature
from forgecruise.invariants import (
    verify_evidence_quad,
)
from forgecruise.models import (
    AcceptanceDecision,
    Actor,
    CapabilityStatus,
    DecisionAction,
    EvidenceBundle,
    EvidenceQuad,
    ExceptionRootCause,
    MergeIntent,
    MergeIntentState,
    MergeTier,
    Project,
    RevisionStatus,
    Run,
    RunState,
    VCSCapabilities,
    VCSSnapshot,
)
from forgecruise.ports import (
    EnqueueResult,
    LookupResult,
)
from forgecruise.state import TERMINAL_STATES, _new_id


class Merging:
    def effective_merge_tier(
        self,
        project: Project,
        run: Run,
        caps: VCSCapabilities,
    ) -> MergeTier:
        """Determine D8 two-tier merge mode respecting D3 solo production branch guard."""
        if run.solo_mode and run.is_production_branch:
            return MergeTier.GUIDED_MANUAL_MERGE
        strict_protection = caps.merge_tier == MergeTier.PROTECTED_AUTO_MERGE and (
            caps.merge_queue == CapabilityStatus.SUPPORTED
            or (
                caps.require_up_to_date == CapabilityStatus.SUPPORTED
                and caps.required_checks_enforced == CapabilityStatus.SUPPORTED
                and caps.approvals_visibility == CapabilityStatus.SUPPORTED
            )
        )
        return (
            MergeTier.PROTECTED_AUTO_MERGE if strict_protection else MergeTier.GUIDED_MANUAL_MERGE
        )

    def _snapshot_allows_auto_merge(
        self,
        snapshot: VCSSnapshot,
        bundle: EvidenceBundle,
    ) -> tuple[bool, str]:
        if snapshot.base_sha != bundle.quad.target_baseline:
            return False, f"target_baseline_drifted:{snapshot.base_sha}"
        if snapshot.head_sha != bundle.quad.candidate_commit or snapshot.merged:
            return False, "candidate_changed"
        if any(a.state in ("dismissed", "changes_requested") for a in snapshot.approvals):
            return False, "native_approval_revoked"
        required = [check for check in snapshot.checks if check.required]
        if any(
            c.commit_sha != snapshot.head_sha or c.status not in ("pending", "passed")
            for c in required
        ):
            return False, "required_check_failed"
        rules = snapshot.raw.get("rules") or {}
        missing = set(rules.get("checks", {})) - {c.name for c in required}
        if missing or not required or any(c.status == "pending" for c in required):
            return False, "waiting_ci"
        approved = {
            a.reviewer
            for a in snapshot.approvals
            if a.state == "approved" and a.commit_sha == snapshot.head_sha
        }
        if len(approved) < max(1, rules.get("count", 1)):
            return False, "waiting_native_approval"
        if not snapshot.mergeable:
            return False, "incomplete_native_gates"
        return True, ""

    def decide_bundle(
        self,
        *,
        bundle_id: str,
        expected_digest: str,
        action: DecisionAction,
        actor: Actor,
        clauses: list[str] | None = None,
        actual: str = "",
        expected: str = "",
        reason: str = "",
    ) -> tuple[AcceptanceDecision, Run, MergeIntent | None]:
        bundle = self.repo.get_bundle(bundle_id)
        if not bundle:
            raise NotFoundError("Unknown bundle")
        run = self.repo.get_run(bundle.run_id)
        branch = f"target:{run.project_id}:{run.target_branch}"
        with (
            self.locks.setdefault(branch, threading.RLock()),
            self.locks.setdefault(run.run_id, threading.RLock()),
        ):
            if action == DecisionAction.ACCEPT and any(
                r.run_id != run.run_id
                and r.target_branch == run.target_branch
                and (
                    r.remote_pending
                    or r.state == RunState.ACCEPTED
                    or r.substate == ExceptionRootCause.MERGE_TREE_MISMATCH.value
                )
                for r in self.repo.list_runs(run.project_id)
            ):
                raise GateBlockedError("Target awaiting reconciliation")
            return self._decide(
                bundle_id, expected_digest, action, actor, clauses, actual, expected, reason
            )

    def _decide(self, bundle_id, expected_digest, action, actor, clauses, actual, expected, reason):
        """Accept or return an EvidenceBundle with full 4-tuple & anti-self-acceptance guards."""
        with self.repo.transaction():
            bundle = self.repo.get_bundle(bundle_id)
            if bundle is None:
                raise NotFoundError(f"Bundle {bundle_id!r} not found")
            run = self.repo.get_run(bundle.run_id)
            assert run is not None
            project = self.repo.get_project(run.project_id)
            rev = self.repo.get_revision(run.revision_id)
            cand = self.repo.get_candidate(bundle.candidate_id)
            assert project is not None and rev is not None and cand is not None

            if run.state != RunState.READY:
                raise StateTransitionError(
                    f"Run {run.run_id!r} is in state {run.state.value}, expected Ready"
                )
            if run.active_bundle_id != bundle_id:
                raise EvidenceInvalidError(
                    f"Bundle {bundle_id!r} is not the active bundle for run {run.run_id!r}"
                )

            # Designated acceptor & anti-self-acceptance check (R09 / D3)
            if (
                run.solo_mode
                and actor.actor_id != self.repo.list_approvals(rev.revision_id)[0].approver
            ):
                raise ForbiddenError("Only the Solo approver may sign")
            if not run.solo_mode:
                designated = (
                    rev.designated_acceptor or self.repo.list_approvals(rev.revision_id)[0].approver
                )
                if actor.actor_id != designated:
                    raise ForbiddenError(
                        f"Only designated acceptor {designated!r} may decide bundle",
                        details={
                            "actor": actor.actor_id,
                            "designated_acceptor": rev.designated_acceptor,
                        },
                    )
                if actor.actor_id == rev.author:
                    raise SelfApprovalError(
                        f"Self-acceptance forbidden in team mode for actor {actor.actor_id!r}"
                    )

            # Digest binding guard
            if expected_digest != bundle.bundle_digest:
                raise OptimisticLockError(
                    f"Bundle digest mismatch: expected {expected_digest!r}, "
                    f"actual {bundle.bundle_digest!r}",
                    details={
                        "bundle_id": bundle_id,
                        "expected_digest": expected_digest,
                        "actual_digest": bundle.bundle_digest,
                    },
                )

            # Single terminal decision per bundle
            if self.repo.list_decisions(bundle_id):
                raise StateTransitionError(f"Bundle {bundle_id!r} already has a final decision")

            # Live baseline check + 4-tuple quad verification + artifact SHA-256 verification
            version = run.version
        live_snapshot = self.vcs.read_snapshot(project, run.target_branch, cand.pr_ref)
        caps = self.vcs.capabilities(project, run.target_branch)
        with self.repo.transaction():
            run = self.repo.get_run(run.run_id)
            if run.version != version or run.state != RunState.READY:
                raise StateTransitionError("Stale decision")
            drift = (
                live_snapshot.base_sha != bundle.quad.target_baseline
                or live_snapshot.head_sha != cand.head_sha
                or live_snapshot.target_branch != run.target_branch
                or live_snapshot.change_id != cand.pr_ref
                or (
                    live_snapshot.remote_merge_tree_sha
                    and live_snapshot.remote_merge_tree_sha != cand.local_merge_tree_sha
                )
            )
            if drift:
                self._invalidate_run_artifacts(
                    run, f"target_baseline_moved:{live_snapshot.base_sha}"
                )
                self._transition_run(
                    run,
                    RunState.CHECKING,
                    actor="vcs-guard",
                    substate="reverify_baseline_drift",
                    bump_lease=True,
                    updates={"target_baseline_sha": live_snapshot.base_sha},
                    event_type="BaselineDrifted",
                )
        if drift:
            raise EvidenceInvalidError("Target or candidate moved, old bundle invalidated")
        with self.repo.transaction():
            run = self.repo.get_run(run.run_id)
            if run.version != version or run.state != RunState.READY:
                raise StateTransitionError("Stale decision")
            bundle = self.repo.get_bundle(bundle_id)
            self._verify_bound_evidence(run, rev, cand, bundle, live_snapshot)
            now = self.clock.now()
            if action == DecisionAction.RETURN:
                target_clauses = list(clauses or [])
                if (
                    not target_clauses
                    or not reason.strip()
                    or not actual.strip()
                    or not expected.strip()
                ):
                    raise ValidationError(
                        "Returning a bundle requires non-empty 'clauses' and 'reason'"
                    )
                valid_clause_ids = {c.clause_id for c in rev.clauses}
                unknown = set(target_clauses) - valid_clause_ids
                if unknown:
                    raise ValidationError(f"Unknown return clauses: {sorted(unknown)}")
                decision = AcceptanceDecision(
                    decision_id=_new_id("dec"),
                    bundle_id=bundle_id,
                    bundle_digest=bundle.bundle_digest,
                    run_id=run.run_id,
                    actor=actor.actor_id,
                    action=DecisionAction.RETURN,
                    clauses=target_clauses,
                    actual=actual,
                    expected=expected,
                    reason=reason.strip(),
                    solo_mode=run.solo_mode,
                    decided_at=now,
                )
                self.repo.save_decision(decision)
                self.repo.save_bundle(
                    bundle.model_copy(
                        update={"valid": False, "invalidation_reason": "returned_by_acceptor"}
                    )
                )
                run, repair_violation = self._record_and_guard_budget(
                    run,
                    attempt_id=f"return-{decision.decision_id}",
                    seq=1,
                    actor=actor.actor_id,
                    repair_rounds_delta=1,
                )
                if repair_violation is not None:
                    self._emit(
                        event_type="BundleReturned",
                        project_id=run.project_id,
                        aggregate_id=run.run_id,
                        actor=actor.actor_id,
                        cause=decision.decision_id,
                        data={
                            "bundle": bundle_id,
                            "clauses": target_clauses,
                            "round": run.budget_usage.repair_rounds_used,
                            "budget_exhausted": True,
                        },
                    )
                    return decision, run, None

                run = self._transition_run(
                    run,
                    RunState.REPAIR,
                    actor=actor.actor_id,
                    cause=decision.decision_id,
                    substate="returned_for_repair",
                    updates={"feedback": [*run.feedback, decision.model_dump(mode="json")]},
                    bump_lease=True,
                    event_type="BundleReturned",
                    event_data={
                        "bundle": bundle_id,
                        "clauses": target_clauses,
                        "round": run.budget_usage.repair_rounds_used,
                    },
                )
                return decision, run, None

            # Action == ACCEPT
            decision = AcceptanceDecision(
                decision_id=_new_id("dec"),
                bundle_id=bundle_id,
                bundle_digest=bundle.bundle_digest,
                run_id=run.run_id,
                actor=actor.actor_id,
                action=DecisionAction.ACCEPT,
                reason=reason.strip() or "Accepted against all clauses",
                solo_mode=run.solo_mode,
                decided_at=now,
            )
            self.repo.save_decision(decision)

            tier = self.effective_merge_tier(project, run, caps)
            idempotency_key = f"merge:{run.run_id}:{bundle.bundle_id}"

            intent = MergeIntent(
                change_id=cand.pr_ref or "",
                intent_id=_new_id("mrg"),
                idempotency_key=idempotency_key,
                run_id=run.run_id,
                bundle_id=bundle.bundle_id,
                bundle_digest=bundle.bundle_digest,
                target_branch=run.target_branch,
                expected_base_sha=bundle.quad.target_baseline,
                expected_head_sha=bundle.quad.candidate_commit,
                expected_merge_tree_sha=bundle.local_merge_tree_sha,
                merge_tier=tier,
                state=(
                    MergeIntentState.MANUAL_PENDING
                    if tier == MergeTier.GUIDED_MANUAL_MERGE
                    else MergeIntentState.PENDING
                ),
                created_at=now,
                updated_at=now,
            )
            # Persist MergeIntent BEFORE any remote call (crash-recovery invariant!)
            self.repo.save_merge_intent(intent)

            run = self._transition_run(
                run,
                RunState.ACCEPTED,
                actor=actor.actor_id,
                cause=decision.decision_id,
                substate=tier.value,
                event_type="BundleAccepted",
                event_data={
                    "bundle_id": bundle.bundle_id,
                    "merge_tier": tier.value,
                    "intent_id": intent.intent_id,
                    "solo_mode": run.solo_mode,
                },
            )

            if tier == MergeTier.GUIDED_MANUAL_MERGE:
                return decision, run, intent

            # Tier A: Protected auto-merge
            ok, gate_reason = self._snapshot_allows_auto_merge(live_snapshot, bundle)
            if not ok:
                run, intent = self._hold_gate(run, intent, gate_reason)
                return decision, run, intent
            run = self._claim_enqueue(run)

        run, intent = self._send_intent(project, run, intent, actor.actor_id)
        return decision, run, intent

    def _verify_bound_evidence(self, run, rev, cand, bundle, live_snapshot):
        graph = self.repo.get_task_graph(run.run_id)
        required_items = {
            (c.clause_id, k) for c in rev.clauses for k in ("test", "diff", "review", "merge_tree")
        }
        verify_signature(bundle, self.issuer.public)
        if (
            not bundle.valid
            or not cand.valid
            or cand.run_id != run.run_id
            or bundle.run_id != run.run_id
            or run.active_candidate_id != cand.candidate_id
            or bundle.runtime_fingerprint.get("patch") != cand.patch_digest
            or bundle.policy_version != run.policy_version
            or rev.content_digest != rev.compute_content_digest()
            or rev.status != RevisionStatus.APPROVED
            or bundle.local_merge_tree_sha != cand.local_merge_tree_sha
            or graph.compute_digest() != bundle.task_graph_digest
            or not all(i.passed for i in bundle.items)
            or {(i.clause_id, i.kind) for i in bundle.items} != required_items
        ):
            raise EvidenceInvalidError("Evidence binding incomplete")
        expected_quad = EvidenceQuad(
            plan_version=rev.content_digest,
            candidate_commit=cand.head_sha,
            target_baseline=live_snapshot.base_sha,
            verifier_version=bundle.quad.verifier_version,
        )
        verify_evidence_quad(bundle, expected_quad, self.object_store)

    def _hold_gate(self, run, intent, reason):
        if reason in ("waiting_ci", "waiting_native_approval"):
            if run.substate != reason:
                run = self._transition_run(
                    run,
                    RunState.ACCEPTED,
                    actor="merge-gate",
                    cause=intent.intent_id,
                    substate=reason,
                    event_type="MergeGateWaiting",
                )
            return run, intent
        intent = intent.model_copy(
            update={
                "state": MergeIntentState.REJECTED,
                "error": reason,
                "updated_at": self.clock.now(),
            }
        )
        self.repo.save_merge_intent(intent)
        self._invalidate_run_artifacts(run, reason)
        run, _ = self._block_run_with_exception(
            run,
            root_cause=ExceptionRootCause.TAMPER_DETECTED
            if reason == "invalid_evidence"
            else ExceptionRootCause.SEMANTIC_CONFLICT,
            scope_key="gate:" + intent.intent_id,
            summary=reason,
            details={"intent_id": intent.intent_id},
            recovery_condition="Review failed native gates or replace invalid evidence",
            actor="merge-gate",
        )
        return run, intent

    def _claim_enqueue(self, run):
        return self._transition_run(
            run,
            RunState.ACCEPTED,
            actor="merge-gate",
            substate="enqueueing",
            updates={"remote_pending": True},
            event_type="MergeEnqueueStarted",
        )

    def _resume_gate(self, project, run, intent):
        live = self.vcs.read_snapshot(project, run.target_branch, intent.change_id)
        caps = self.vcs.capabilities(project, run.target_branch)
        with self.repo.transaction():
            current = self.repo.get_run(run.run_id)
            if current.version != run.version or current.remote_pending or current.cancel_requested:
                return current
            bundle = self.repo.get_bundle(intent.bundle_id)
            cand = self.repo.get_candidate(bundle.candidate_id)
            rev = self.repo.get_revision(run.revision_id)
            decisions = self.repo.list_decisions(bundle.bundle_id)
            if (
                run.active_bundle_id != intent.bundle_id
                or intent.bundle_digest != bundle.bundle_digest
                or intent.expected_head_sha != cand.head_sha
                or intent.expected_base_sha != cand.base_sha
                or intent.expected_merge_tree_sha != cand.local_merge_tree_sha
                or intent.target_branch != run.target_branch
                or live.change_id != cand.pr_ref
                or intent.change_id != cand.pr_ref
                or live.target_branch != run.target_branch
                or live.head_sha != cand.head_sha
                or live.merged
                or len(decisions) != 1
                or decisions[0].action != DecisionAction.ACCEPT
                or decisions[0].bundle_digest != bundle.bundle_digest
            ):
                return self._hold_gate(run, intent, "invalid_evidence")[0]
            if live.base_sha != intent.expected_base_sha:
                self.notify_target_moved(
                    project_id=run.project_id,
                    target_branch=run.target_branch,
                    new_base_sha=live.base_sha,
                )
                return self.repo.get_run(run.run_id)
            if (
                live.remote_merge_tree_sha
                and live.remote_merge_tree_sha != intent.expected_merge_tree_sha
            ):
                return self._hold_gate(run, intent, "invalid_evidence")[0]
            if self.effective_merge_tier(project, run, caps) != MergeTier.PROTECTED_AUTO_MERGE:
                return self._hold_gate(run, intent, "protection_changed")[0]
            ok, reason = self._snapshot_allows_auto_merge(live, bundle)
            if not ok:
                return self._hold_gate(run, intent, reason)[0]
            try:
                self._verify_bound_evidence(run, rev, cand, bundle, live)
            except EvidenceInvalidError:
                return self._hold_gate(run, intent, "invalid_evidence")[0]
            run = self._claim_enqueue(run)
        return self._send_intent(project, run, intent, "reconciler")[0]

    def _send_intent(self, project, run, intent, actor_id):
        try:
            enq = self.vcs.enqueue(
                idempotency_key=intent.idempotency_key,
                project=project,
                intent=intent,
                merge_tier=intent.merge_tier,
            )
        except (OSError, InfraError):
            enq = EnqueueResult(status="unknown", reason="remote call failed")
        with self.repo.transaction():
            run = self.repo.get_run(run.run_id)
            if enq.status == "rejected" and enq.deferred_ci:
                if run.cancel_requested:
                    intent, run = self._apply_lookup_result(
                        run=run,
                        intent=intent,
                        lookup=LookupResult(status="not_executed"),
                        actor=actor_id,
                    )
                    return run, intent
                return self._hold_gate(
                    run.model_copy(update={"remote_pending": False}), intent, "waiting_ci"
                )
            intent, run = self._apply_enqueue_result(
                project=project,
                run=run,
                intent=intent,
                enq_status=enq.status,
                remote_handle=enq.remote_handle,
                merge_commit_sha=enq.merge_commit_sha,
                actual_merge_tree_sha=enq.actual_merge_tree_sha,
                reason=enq.reason,
                actor=actor_id,
            )
        if enq.status == "confirmed":
            run = self.reconcile_run(run.run_id)
            intent = self.repo.get_merge_intent(intent.intent_id)
        return run, intent

    def _apply_enqueue_result(
        self,
        *,
        project: Project,
        run: Run,
        intent: MergeIntent,
        enq_status: str,
        remote_handle: str | None,
        merge_commit_sha: str | None,
        actual_merge_tree_sha: str | None,
        reason: str,
        actor: str,
    ) -> tuple[MergeIntent, Run]:
        now = self.clock.now()
        if enq_status == "confirmed":
            intent = intent.model_copy(
                update={
                    "remote_handle": remote_handle,
                    "merge_commit_sha": merge_commit_sha,
                    "actual_merge_tree_sha": actual_merge_tree_sha,
                    "updated_at": now,
                }
            )
            self.repo.save_merge_intent(intent)
            return intent, run

        if enq_status in ("queued", "pending_202"):
            intent = intent.model_copy(
                update={
                    "state": MergeIntentState.ENQUEUED,
                    "remote_handle": remote_handle,
                    "updated_at": now,
                }
            )
            self.repo.save_merge_intent(intent)
            run = run.model_copy(
                update={
                    "substate": "waiting_remote_merge",
                    "remote_pending": True,
                    "updated_at": now,
                }
            )
            self.repo.save_run(run)
            return intent, run

        if enq_status == "rejected":
            intent = intent.model_copy(
                update={
                    "state": MergeIntentState.REJECTED,
                    "remote_handle": remote_handle,
                    "error": reason,
                    "updated_at": now,
                }
            )
            self.repo.save_merge_intent(intent)
            self._invalidate_run_artifacts(run, f"merge_rejected:{reason}")
            run = self._transition_run(
                run,
                RunState.CHECKING,
                actor=actor,
                cause=intent.intent_id,
                substate="merge_rejected",
                bump_lease=True,
                updates={"remote_pending": False},
            )
            return intent, run

        # Unknown state -> Block and require lookup reconciliation before any retry!
        intent = intent.model_copy(
            update={
                "state": MergeIntentState.UNKNOWN,
                "remote_handle": remote_handle,
                "error": reason or "unknown_remote_outcome",
                "updated_at": now,
            }
        )
        self.repo.save_merge_intent(intent)
        run, _ = self._block_run_with_exception(
            run,
            root_cause=ExceptionRootCause.REMOTE_UNKNOWN,
            scope_key=f"remote:{intent.intent_id}",
            summary=f"Remote merge outcome unknown for intent {intent.intent_id}: {reason}",
            details={"intent_id": intent.intent_id, "remote_handle": remote_handle},
            recovery_condition="Reconcile via VCS lookup before taking further action",
            actor=actor,
            cause=intent.intent_id,
        )
        return intent, run

    def _apply_lookup_result(
        self,
        *,
        run: Run,
        intent: MergeIntent,
        lookup: Any,
        actor: str,
    ) -> tuple[MergeIntent, Run]:
        now = self.clock.now()
        if lookup.status == "merged" and (
            not lookup.merge_commit_sha or not lookup.actual_merge_tree_sha
        ):
            lookup = LookupResult(status="unknown", reason="Missing actual commit or tree")
        if lookup.status == "merged":
            # Verify merge tree matches expected local_merge_tree_sha!
            if (
                not lookup.merge_commit_sha
                or not lookup.actual_merge_tree_sha
                or lookup.actual_merge_tree_sha != intent.expected_merge_tree_sha
            ):
                intent = intent.model_copy(
                    update={
                        "state": MergeIntentState.REJECTED,
                        "merge_commit_sha": lookup.merge_commit_sha,
                        "actual_merge_tree_sha": lookup.actual_merge_tree_sha,
                        "error": "merge_tree_mismatch",
                        "updated_at": now,
                    }
                )
                self.repo.save_merge_intent(intent)
                run = run.model_copy(update={"remote_pending": False})
                self.repo.save_run(run)
                run, _ = self._block_run_with_exception(
                    run,
                    root_cause=ExceptionRootCause.MERGE_TREE_MISMATCH,
                    scope_key=f"tree_mismatch:{intent.intent_id}",
                    summary=(
                        f"Post-merge tree mismatch: expected {intent.expected_merge_tree_sha}, "
                        f"actual {lookup.actual_merge_tree_sha}"
                    ),
                    details={
                        "expected_tree": intent.expected_merge_tree_sha,
                        "actual_tree": lookup.actual_merge_tree_sha,
                        "merge_commit_sha": lookup.merge_commit_sha,
                    },
                    recovery_condition="Audit unexpected commits on target branch",
                    actor=actor,
                    cause=intent.intent_id,
                )
                return intent, run

            # Idempotent single finalization to Merged
            intent = intent.model_copy(
                update={
                    "state": MergeIntentState.MERGED,
                    "remote_handle": lookup.remote_handle or intent.remote_handle,
                    "merge_commit_sha": lookup.merge_commit_sha,
                    "actual_merge_tree_sha": lookup.actual_merge_tree_sha,
                    "updated_at": now,
                }
            )
            self.repo.save_merge_intent(intent)
            if run.state == RunState.MERGED:
                return intent, run
            if run.state == RunState.BLOCKED:
                # Reconciled confirmed merge after crash/unknown
                run = run.model_copy(
                    update={
                        "state": RunState.MERGED,
                        "substate": "reconciled_merged",
                        "remote_pending": False,
                        "version": run.version + 1,
                        "updated_at": now,
                    }
                )
                self.repo.save_run(run)
                self._emit(
                    event_type="RunMerged",
                    project_id=run.project_id,
                    aggregate_id=run.run_id,
                    actor=actor,
                    cause=intent.intent_id,
                    data={
                        "merge_commit_sha": intent.merge_commit_sha,
                        "merge_tree_sha": intent.actual_merge_tree_sha,
                        "reconciled": True,
                    },
                )
                return intent, run
            run = self._transition_run(
                run,
                RunState.MERGED,
                actor=actor,
                cause=intent.intent_id,
                substate="verified_tree_match",
                updates={"remote_pending": False},
                event_type="RunMerged",
                event_data={
                    "merge_commit_sha": intent.merge_commit_sha,
                    "merge_tree_sha": intent.actual_merge_tree_sha,
                },
            )
            return intent, run

        if lookup.status in ("not_executed", "rejected"):
            intent = intent.model_copy(
                update={
                    "state": MergeIntentState.REJECTED,
                    "error": lookup.reason,
                    "updated_at": now,
                }
            )
            self.repo.save_merge_intent(intent)
            if run.cancel_requested or run.substate == "waiting_remote_verdict":
                # Pending cancel/supersede can now safely finalize
                if run.state != RunState.BLOCKED:
                    run = self._transition_run(
                        run,
                        RunState.BLOCKED,
                        actor=actor,
                        cause=intent.intent_id,
                        bump_lease=True,
                        updates={"remote_pending": False},
                    )
                run = self._transition_run(
                    run,
                    RunState.CLOSED,
                    actor=actor,
                    cause=intent.intent_id,
                    substate="cancelled_after_reconcile",
                    bump_lease=True,
                    updates={"remote_pending": False},
                )
                return intent, run
            if (
                run.state == RunState.BLOCKED
                and run.substate == ExceptionRootCause.REMOTE_UNKNOWN.value
            ):
                run = run.model_copy(update={"state": RunState.ACCEPTED})
            if run.state == RunState.ACCEPTED:
                self._invalidate_run_artifacts(run, "reconcile_not_executed")
                run = self._transition_run(
                    run,
                    RunState.CHECKING,
                    actor=actor,
                    cause=intent.intent_id,
                    substate="reconciled_retry",
                    bump_lease=True,
                    updates={"remote_pending": False},
                )
            return intent, run

        if lookup.status == "pending":
            return intent, run

        # Still unknown -> remain Blocked, never blindly resend
        run = run.model_copy(update={"remote_pending": True})
        self.repo.save_run(run)
        intent = intent.model_copy(
            update={"state": MergeIntentState.UNKNOWN, "error": lookup.reason, "updated_at": now}
        )
        self.repo.save_merge_intent(intent)
        run, _ = self._block_run_with_exception(
            run,
            root_cause=ExceptionRootCause.REMOTE_UNKNOWN,
            scope_key=f"remote:{intent.intent_id}",
            summary=f"Remote state remains unknown for intent {intent.intent_id}",
            details={"intent_id": intent.intent_id, "reason": lookup.reason},
            recovery_condition="Wait for remote status visibility and re-run reconcile",
            actor=actor,
            cause=intent.intent_id,
        )
        return intent, run

    def reconcile_run(self, run_id: str, *, actor: Actor | None = None) -> Run:
        with self.locks.setdefault(run_id, threading.RLock()):
            return self._reconcile(run_id, actor)

    def _reconcile(self, run_id, actor):
        """Crash-recovery / 202 / manual-merge reconciliation (lookup first, never blind retry)."""
        actor_id = actor.actor_id if actor else "reconciler"
        if self.repo.execute("SELECT 1 FROM publications WHERE run_id=?", (run_id,)):
            return self._publish(self.repo.get_run(run_id), actor_id, recover=True)
        with self.repo.transaction():
            run = self.repo.get_run(run_id)
            if run is None:
                raise NotFoundError(f"Run {run_id!r} not found")
            if run.state in TERMINAL_STATES:
                return run
            project = self.repo.get_project(run.project_id)
            assert project is not None
            intents = self.repo.list_merge_intents(run.run_id)
            if not intents:
                return run
            latest = intents[-1]
            if latest.state in (
                MergeIntentState.MERGED,
                MergeIntentState.CANCELLED,
                MergeIntentState.REJECTED,
            ):
                return run
        if (
            run.state == RunState.ACCEPTED
            and not run.remote_pending
            and latest.state == MergeIntentState.PENDING
            and run.substate in ("waiting_ci", "waiting_native_approval")
        ):
            return self._resume_gate(project, run, latest)
        try:
            lookup = self.vcs.lookup(project=project, intent=latest)
        except (OSError, InfraError):
            lookup = LookupResult(status="unknown", reason="lookup failed")
        with self.repo.transaction():
            run = self.repo.get_run(run_id)
            if run.state in TERMINAL_STATES:
                return run
            if lookup.status in ("not_executed", "rejected") or (
                lookup.status == "merged"
                and lookup.actual_merge_tree_sha
                and lookup.merge_commit_sha
            ):
                self._clear_remote(run, f"remote:{latest.intent_id}")
            _, run = self._apply_lookup_result(
                run=run, intent=latest, lookup=lookup, actor=actor_id
            )
            return run
