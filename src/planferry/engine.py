"""Deterministic PlanFerry 0.3 core engine (M1–M8 state machine & guards)."""

from __future__ import annotations

import statistics
import uuid
from pathlib import Path
from typing import Any

from planferry.budget import (
    BudgetViolation,
    apply_budget_increment,
    evaluate_budget_limits,
    record_budget_consumption,
)
from planferry.canonical import sha256_bytes, sha256_canonical
from planferry.errors import (
    EvidenceInvalidError,
    ForbiddenError,
    GateBlockedError,
    LeaseStaleError,
    NotFoundError,
    OptimisticLockError,
    ProtectedPathViolationError,
    SelfApprovalError,
    StateTransitionError,
    ValidationError,
)
from planferry.git_native import export_plan_file, import_plan_file
from planferry.invariants import (
    detect_graph_cycle,
    validate_patch_paths,
    validate_task_graph,
    verify_evidence_quad,
)
from planferry.models import (
    AcceptanceDecision,
    Actor,
    ActorRole,
    Approval,
    Attempt,
    AttemptState,
    BudgetUsage,
    Candidate,
    CapabilityStatus,
    DecisionAction,
    DependencyKind,
    EvidenceBundle,
    EvidenceItem,
    EvidenceQuad,
    ExceptionRecord,
    ExceptionRootCause,
    ExceptionState,
    ExperimentRecord,
    ExperimentState,
    HarnessEvent,
    MergeIntent,
    MergeIntentState,
    MergeTier,
    NodeState,
    Plan,
    PlanDraft,
    PlanRevision,
    Project,
    ReviewComment,
    RevisionStatus,
    Run,
    RunState,
    TaskNode,
    VCSCapabilities,
    VCSSnapshot,
)
from planferry.ports import (
    AgentRunner,
    ArtifactStore,
    Clock,
    StateRepository,
    SystemClock,
    VCSProvider,
    Verifier,
)

ALLOWED_TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    RunState.QUEUED: frozenset({RunState.RUNNING, RunState.BLOCKED}),
    RunState.RUNNING: frozenset({RunState.CHECKING, RunState.REPAIR, RunState.BLOCKED}),
    RunState.CHECKING: frozenset({RunState.READY, RunState.REPAIR, RunState.BLOCKED}),
    RunState.READY: frozenset(
        {RunState.REPAIR, RunState.ACCEPTED, RunState.CHECKING, RunState.BLOCKED}
    ),
    RunState.REPAIR: frozenset({RunState.RUNNING, RunState.BLOCKED}),
    RunState.ACCEPTED: frozenset({RunState.MERGED, RunState.CHECKING, RunState.BLOCKED}),
    RunState.BLOCKED: frozenset({RunState.QUEUED, RunState.CLOSED}),
    RunState.MERGED: frozenset(),
    RunState.CLOSED: frozenset(),
}

TERMINAL_STATES: frozenset[RunState] = frozenset({RunState.MERGED, RunState.CLOSED})


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


class PlanFerryEngine:
    """Single-writer deterministic control plane engine implementing M1–M8."""

    def __init__(
        self,
        *,
        repo: StateRepository,
        object_store: ArtifactStore,
        vcs: VCSProvider,
        agent: AgentRunner,
        verifier: Verifier,
        clock: Clock | None = None,
    ) -> None:
        self.repo = repo
        self.object_store = object_store
        self.vcs = vcs
        self.agent = agent
        self.verifier = verifier
        self.clock: Clock = clock or SystemClock()

    # ------------------------------------------------------------------
    # Internal Event & State Transition Helpers
    # ------------------------------------------------------------------

    def _emit(
        self,
        *,
        event_type: str,
        project_id: str,
        aggregate_id: str,
        actor: str,
        cause: str = "",
        data: dict[str, Any] | None = None,
        event_id: str | None = None,
    ) -> HarnessEvent:
        ev = HarnessEvent(
            id=event_id or _new_id("ev"),
            type=event_type,
            project=project_id,
            aggregate=aggregate_id,
            at=self.clock.now(),
            actor=actor,
            cause=cause,
            data=data or {},
        )
        return self.repo.append_event(ev)

    def _transition_run(
        self,
        run: Run,
        target: RunState,
        *,
        actor: str,
        cause: str = "",
        substate: str = "",
        bump_lease: bool = False,
        updates: dict[str, Any] | None = None,
        event_type: str | None = None,
        event_data: dict[str, Any] | None = None,
    ) -> Run:
        if run.state != target and target not in ALLOWED_TRANSITIONS[run.state]:
            raise StateTransitionError(
                f"Invalid run transition {run.state.value} -> {target.value} on {run.run_id}",
                details={"run_id": run.run_id, "from": run.state.value, "to": target.value},
            )
        prev_state = run.state
        patch: dict[str, Any] = {
            "state": target,
            "substate": substate,
            "version": run.version + 1,
            "updated_at": self.clock.now(),
        }
        if bump_lease:
            patch["lease_epoch"] = run.lease_epoch + 1
        if updates:
            patch.update(updates)
        updated = run.model_copy(update=patch)
        self.repo.save_run(updated)
        self._emit(
            event_type=event_type or f"Run{target.value}",
            project_id=updated.project_id,
            aggregate_id=updated.run_id,
            actor=actor,
            cause=cause,
            data={
                "from": prev_state.value,
                "to": target.value,
                "substate": substate,
                "lease_epoch": updated.lease_epoch,
                **(event_data or {}),
            },
        )
        return updated

    def _block_run_with_exception(
        self,
        run: Run,
        *,
        root_cause: ExceptionRootCause,
        scope_key: str,
        summary: str,
        details: dict[str, Any],
        recovery_condition: str,
        actor: str,
        cause: str = "",
        assigned_role: ActorRole = ActorRole.ADMIN,
        bump_lease: bool = True,
    ) -> tuple[Run, ExceptionRecord]:
        exc = ExceptionRecord(
            exception_id=_new_id("exc"),
            project_id=run.project_id,
            run_id=run.run_id,
            root_cause=root_cause,
            scope_key=scope_key,
            summary=summary,
            details=details,
            recovery_condition=recovery_condition,
            affected_run_ids=[run.run_id],
            assigned_role=assigned_role,
            created_at=self.clock.now(),
        )
        stored_exc = self.repo.upsert_open_exception(exc)
        if run.state != RunState.BLOCKED and run.state not in TERMINAL_STATES:
            run = self._transition_run(
                run,
                RunState.BLOCKED,
                actor=actor,
                cause=cause or stored_exc.exception_id,
                substate=root_cause.value,
                bump_lease=bump_lease,
                event_type="RunBlocked",
                event_data={
                    "root_cause": root_cause.value,
                    "exception_id": stored_exc.exception_id,
                    "summary": summary,
                },
            )
        else:
            self._emit(
                event_type="ExceptionUpdated",
                project_id=run.project_id,
                aggregate_id=run.run_id,
                actor=actor,
                cause=stored_exc.exception_id,
                data={"root_cause": root_cause.value, "summary": summary},
            )
        return run, stored_exc

    # ------------------------------------------------------------------
    # M1: Projects, Plans, Drafts, Comments, Git-native Sync, Revisions
    # ------------------------------------------------------------------

    def create_project(
        self,
        *,
        project_id: str,
        name: str,
        repo_path: str,
        vcs_adapter: str = "local-bare",
        default_branch: str = "main",
        production_branches: list[str] | None = None,
        solo_mode_allowed: bool = True,
        actor: Actor | None = None,
    ) -> Project:
        with self.repo.transaction():
            project = Project(
                project_id=project_id,
                name=name,
                repo_path=repo_path,
                vcs_adapter=vcs_adapter,
                default_branch=default_branch,
                production_branches=production_branches or ["main", "master"],
                solo_mode_allowed=solo_mode_allowed,
                created_at=self.clock.now(),
            )
            self.repo.save_project(project)
            self._emit(
                event_type="ProjectCreated",
                project_id=project.project_id,
                aggregate_id=project.project_id,
                actor=actor.actor_id if actor else "system",
                data={"name": name, "vcs_adapter": vcs_adapter},
            )
            return project

    def create_plan(
        self,
        *,
        project_id: str,
        plan_id: str,
        draft: PlanDraft,
        actor: Actor,
    ) -> Plan:
        with self.repo.transaction():
            if self.repo.get_project(project_id) is None:
                raise NotFoundError(f"Project {project_id!r} not found")
            if self.repo.get_plan(plan_id) is not None:
                raise ValidationError(f"Plan {plan_id!r} already exists")
            now = self.clock.now()
            plan = Plan(
                plan_id=plan_id,
                project_id=project_id,
                author=actor.actor_id,
                draft=draft,
                created_at=now,
                updated_at=now,
            )
            stored = self.repo.save_plan(plan)
            self._emit(
                event_type="PlanCreated",
                project_id=project_id,
                aggregate_id=plan_id,
                actor=actor.actor_id,
                data={"etag": stored.etag, "title": draft.title},
            )
            return stored

    def update_draft(
        self,
        *,
        plan_id: str,
        draft: PlanDraft,
        expected_etag: str,
        actor: Actor,
    ) -> Plan:
        with self.repo.transaction():
            existing = self.repo.get_plan(plan_id)
            if existing is None:
                raise NotFoundError(f"Plan {plan_id!r} not found")
            updated = existing.model_copy(update={"draft": draft, "updated_at": self.clock.now()})
            stored = self.repo.save_plan(updated, expected_etag=expected_etag)
            self._emit(
                event_type="PlanDraftUpdated",
                project_id=stored.project_id,
                aggregate_id=plan_id,
                actor=actor.actor_id,
                data={"version": stored.version, "etag": stored.etag},
            )
            return stored

    def import_git_plan(
        self,
        *,
        project_id: str,
        file_path: str | Path,
        actor: Actor,
        expected_etag: str | None = None,
    ) -> Plan:
        plan_id, file_author, file_etag, draft = import_plan_file(file_path)
        with self.repo.transaction():
            existing = self.repo.get_plan(plan_id)
            if existing is None:
                author = Actor(actor_id=file_author or actor.actor_id, role=actor.role)
                return self.create_plan(
                    project_id=project_id,
                    plan_id=plan_id,
                    draft=draft,
                    actor=author,
                )
            etag_to_check = expected_etag if expected_etag is not None else (file_etag or "")
            return self.update_draft(
                plan_id=plan_id,
                draft=draft,
                expected_etag=etag_to_check,
                actor=actor,
            )

    def export_git_plan(self, *, plan_id: str, file_path: str | Path) -> tuple[Plan, Path]:
        plan = self.repo.get_plan(plan_id)
        if plan is None:
            raise NotFoundError(f"Plan {plan_id!r} not found")
        written = export_plan_file(plan, file_path)
        return plan, written

    def add_comment(
        self,
        *,
        plan_id: str,
        clause_id: str,
        body: str,
        blocking: bool,
        actor: Actor,
    ) -> ReviewComment:
        if not body.strip():
            raise ValidationError("Review comment body must not be empty")
        with self.repo.transaction():
            plan = self.repo.get_plan(plan_id)
            if plan is None:
                raise NotFoundError(f"Plan {plan_id!r} not found")
            matching = [c for c in plan.draft.clauses if c.clause_id == clause_id]
            if not matching:
                raise ValidationError(
                    f"Clause {clause_id!r} not found in plan {plan_id!r}",
                    details={"plan_id": plan_id, "clause_id": clause_id},
                )
            comment = ReviewComment(
                comment_id=_new_id("cmt"),
                plan_id=plan_id,
                clause_id=clause_id,
                clause_digest=matching[0].digest(),
                author=actor.actor_id,
                body=body.strip(),
                blocking=blocking,
                created_at=self.clock.now(),
            )
            self.repo.save_comment(comment)
            self._emit(
                event_type="ReviewCommentAdded",
                project_id=plan.project_id,
                aggregate_id=plan_id,
                actor=actor.actor_id,
                cause=comment.comment_id,
                data={"clause_id": clause_id, "blocking": blocking},
            )
            return comment

    def resolve_comment(self, *, comment_id: str, actor: Actor) -> ReviewComment:
        with self.repo.transaction():
            comment = self.repo.get_comment(comment_id)
            if comment is None:
                raise NotFoundError(f"Comment {comment_id!r} not found")
            plan = self.repo.get_plan(comment.plan_id)
            assert plan is not None
            updated = comment.model_copy(
                update={
                    "resolved": True,
                    "resolved_by": actor.actor_id,
                    "resolved_at": self.clock.now(),
                }
            )
            self.repo.save_comment(updated)
            self._emit(
                event_type="ReviewCommentResolved",
                project_id=plan.project_id,
                aggregate_id=plan.plan_id,
                actor=actor.actor_id,
                cause=comment_id,
            )
            return updated

    def _check_project_dependency_cycles(
        self, project_id: str, plan_id: str, deps: list[Any]
    ) -> None:
        adjacency: dict[str, set[str]] = {}
        for plan in self.repo.list_plans(project_id):
            pid = plan.plan_id
            adjacency.setdefault(pid, set())
            for dep in plan.draft.dependencies:
                adjacency[pid].add(dep.upstream_plan_id)
            for rev in self.repo.list_revisions(pid):
                if rev.status in (RevisionStatus.PROPOSED, RevisionStatus.APPROVED):
                    for dep in rev.dependencies:
                        adjacency[pid].add(dep.upstream_plan_id)
        adjacency.setdefault(plan_id, set())
        for dep in deps:
            if dep.upstream_plan_id == plan_id:
                raise ValidationError(
                    f"Self-dependency forbidden on plan {plan_id!r}",
                    details={"cycle_path": [plan_id, plan_id]},
                )
            adjacency[plan_id].add(dep.upstream_plan_id)
        cycle = detect_graph_cycle(adjacency)
        if cycle is not None:
            raise ValidationError(
                f"Cross-plan dependency cycle detected: {' -> '.join(cycle)}",
                details={"cycle_path": cycle},
            )

    def create_revision(
        self,
        *,
        plan_id: str,
        actor: Actor,
        supersedes_revision_id: str | None = None,
    ) -> PlanRevision:
        with self.repo.transaction():
            plan = self.repo.get_plan(plan_id)
            if plan is None:
                raise NotFoundError(f"Plan {plan_id!r} not found")
            draft = plan.draft
            if not draft.clauses:
                raise ValidationError(
                    f"Cannot freeze revision for plan {plan_id!r}: clauses list is empty"
                )
            if not draft.verify_commands:
                raise ValidationError(
                    f"Cannot freeze revision for plan {plan_id!r}: verify_commands is empty"
                )

            # Verify referenced upstream revisions exist & contract digests match
            for dep in draft.dependencies:
                up_rev = self.repo.get_revision(dep.upstream_revision_id)
                if up_rev is None:
                    raise ValidationError(
                        f"Upstream revision {dep.upstream_revision_id!r} not found"
                    )
                if up_rev.plan_id != dep.upstream_plan_id:
                    raise ValidationError(
                        f"Upstream revision {dep.upstream_revision_id!r} does not belong to "
                        f"plan {dep.upstream_plan_id!r}"
                    )
            self._check_project_dependency_cycles(plan.project_id, plan_id, draft.dependencies)

            existing_revs = self.repo.list_revisions(plan_id)
            next_seq = (existing_revs[-1].seq + 1) if existing_revs else 1
            revision_id = f"{plan_id}@r{next_seq}"
            rev = PlanRevision(
                revision_id=revision_id,
                plan_id=plan_id,
                project_id=plan.project_id,
                seq=next_seq,
                author=actor.actor_id,
                title=draft.title,
                summary=draft.summary,
                non_goals=list(draft.non_goals),
                inputs_outputs=list(draft.inputs_outputs),
                risks=list(draft.risks),
                clauses=list(draft.clauses),
                protected_paths=list(draft.protected_paths),
                verify_commands=list(draft.verify_commands),
                verifier_version=draft.verifier_version,
                dependencies=list(draft.dependencies),
                budget_limits=draft.budget_limits.model_copy(deep=True),
                target_branch=draft.target_branch,
                designated_acceptor=draft.designated_acceptor,
                policy_version=draft.policy_version,
                supersedes_revision_id=supersedes_revision_id,
                created_at=self.clock.now(),
            )
            rev = rev.model_copy(
                update={
                    "content_digest": rev.compute_content_digest(),
                    "contract_digest": rev.compute_contract_digest(),
                }
            )
            self.repo.save_revision(rev)
            updated_plan = plan.model_copy(
                update={"latest_revision_id": rev.revision_id, "updated_at": self.clock.now()}
            )
            self.repo.save_plan(updated_plan, expected_etag=plan.etag)
            self._emit(
                event_type="RevisionCreated",
                project_id=plan.project_id,
                aggregate_id=plan_id,
                actor=actor.actor_id,
                cause=rev.revision_id,
                data={"revision_id": rev.revision_id, "content_digest": rev.content_digest},
            )
            return rev

    def _invalidate_run_artifacts(self, run: Run, reason: str) -> None:
        for cand in self.repo.list_candidates(run.run_id):
            if cand.valid:
                self.repo.save_candidate(
                    cand.model_copy(update={"valid": False, "invalidation_reason": reason})
                )
        for bundle in self.repo.list_bundles(run.run_id):
            if bundle.valid:
                self.repo.save_bundle(
                    bundle.model_copy(update={"valid": False, "invalidation_reason": reason})
                )

    def _propagate_upstream_invalidation(
        self,
        *,
        project_id: str,
        superseded_revision_id: str,
        new_revision_id: str,
        actor: str,
    ) -> list[str]:
        """Propagate invalidation ONLY to affected downstream runs (BFS)."""
        affected_run_ids: list[str] = []
        queue_rev_ids: list[str] = [superseded_revision_id]
        visited_revs: set[str] = {superseded_revision_id}
        all_runs = self.repo.list_runs(project_id)

        while queue_rev_ids:
            current_up = queue_rev_ids.pop(0)
            for candidate_run in all_runs:
                if candidate_run.state in TERMINAL_STATES:
                    continue
                if candidate_run.run_id in affected_run_ids:
                    continue
                dep_rev = self.repo.get_revision(candidate_run.revision_id)
                if dep_rev is None:
                    continue
                depends_on_up = any(
                    d.upstream_revision_id == current_up for d in dep_rev.dependencies
                )
                if not depends_on_up:
                    continue
                self._invalidate_run_artifacts(
                    candidate_run,
                    f"upstream_superseded:{superseded_revision_id}->{new_revision_id}",
                )
                if candidate_run.remote_pending:
                    updated = candidate_run.model_copy(
                        update={
                            "substate": "waiting_remote_verdict",
                            "updated_at": self.clock.now(),
                        }
                    )
                    self.repo.save_run(updated)
                else:
                    self._block_run_with_exception(
                        candidate_run,
                        root_cause=ExceptionRootCause.DEPENDENCY_INVALIDATED,
                        scope_key=f"upstream:{superseded_revision_id}",
                        summary=(
                            f"Upstream revision {superseded_revision_id} superseded by "
                            f"{new_revision_id}"
                        ),
                        details={
                            "superseded_revision_id": superseded_revision_id,
                            "new_revision_id": new_revision_id,
                            "downstream_run_id": candidate_run.run_id,
                        },
                        recovery_condition=(
                            "Rebind downstream plan to new upstream revision and re-approve"
                        ),
                        actor=actor,
                        cause=new_revision_id,
                    )
                affected_run_ids.append(candidate_run.run_id)
                if dep_rev.revision_id not in visited_revs:
                    visited_revs.add(dep_rev.revision_id)
                    queue_rev_ids.append(dep_rev.revision_id)

        return affected_run_ids

    def approve_revision(
        self,
        *,
        revision_id: str,
        expected_digest: str,
        actor: Actor,
        solo_mode: bool = False,
        supersedes_revision_id: str | None = None,
    ) -> tuple[Approval, Run, list[str]]:
        """Atomically validate & approve a PlanRevision, creating at most one Run (R02/T02)."""
        with self.repo.transaction():
            rev = self.repo.get_revision(revision_id)
            if rev is None:
                raise NotFoundError(f"Revision {revision_id!r} not found")
            project = self.repo.get_project(rev.project_id)
            plan = self.repo.get_plan(rev.plan_id)
            assert project is not None and plan is not None

            if not rev.clauses:
                raise ValidationError("Cannot approve revision with empty clauses")

            # Check unresolved blocking comments on the plan
            unresolved_blockers = [
                c for c in self.repo.list_comments(rev.plan_id) if c.blocking and not c.resolved
            ]
            if unresolved_blockers:
                raise ValidationError(
                    f"Cannot approve {revision_id}: {len(unresolved_blockers)} unresolved "
                    f"blocking comment(s)",
                    details={"blocking_comments": [c.comment_id for c in unresolved_blockers]},
                )

            # Digest match guard (reject stale digest)
            if expected_digest != rev.content_digest:
                raise OptimisticLockError(
                    f"Revision digest mismatch on {revision_id}: "
                    f"expected {expected_digest!r}, actual {rev.content_digest!r}",
                    details={
                        "revision_id": revision_id,
                        "expected_digest": expected_digest,
                        "actual_digest": rev.content_digest,
                    },
                )

            # Anti-self-approval / Solo mode guard (D3)
            if solo_mode:
                if not project.solo_mode_allowed:
                    raise ForbiddenError(f"Project {project.project_id!r} does not allow solo_mode")
            else:
                if actor.actor_id == rev.author:
                    raise SelfApprovalError(
                        f"Self-approval forbidden in team mode: actor {actor.actor_id!r} "
                        f"authored revision {revision_id!r}",
                        details={"actor": actor.actor_id, "revision_id": revision_id},
                    )

            # Check idempotent concurrent valid approval -> at most ONE Run per revision!
            existing_run = self.repo.get_run_by_revision(revision_id)
            if existing_run is not None:
                approvals = self.repo.list_approvals(revision_id)
                return approvals[0], existing_run, []

            if rev.status in (RevisionStatus.SUPERSEDED, RevisionStatus.WITHDRAWN):
                raise StateTransitionError(
                    f"Cannot approve revision {revision_id} in status {rev.status.value}"
                )

            effective_supersede = supersedes_revision_id or rev.supersedes_revision_id
            inherited_usage = BudgetUsage()
            affected_downstream: list[str] = []

            if effective_supersede:
                old_rev = self.repo.get_revision(effective_supersede)
                if old_rev is None:
                    raise NotFoundError(f"Superseded revision {effective_supersede!r} not found")
                self.repo.save_revision(
                    old_rev.model_copy(update={"status": RevisionStatus.SUPERSEDED})
                )
                old_run = self.repo.get_run_by_revision(effective_supersede)
                if old_run is not None:
                    # Inherit cumulative budget consumption so superseding never resets budget
                    inherited_usage = old_run.budget_usage.model_copy(deep=True)
                    self._invalidate_run_artifacts(old_run, f"superseded_by:{revision_id}")
                    if old_run.state not in TERMINAL_STATES:
                        if old_run.remote_pending:
                            self.repo.save_run(
                                old_run.model_copy(
                                    update={
                                        "substate": "waiting_remote_verdict",
                                        "updated_at": self.clock.now(),
                                    }
                                )
                            )
                        else:
                            if old_run.state != RunState.BLOCKED:
                                old_run = self._transition_run(
                                    old_run,
                                    RunState.BLOCKED,
                                    actor=actor.actor_id,
                                    cause=revision_id,
                                    substate="superseded",
                                    bump_lease=True,
                                )
                            self._transition_run(
                                old_run,
                                RunState.CLOSED,
                                actor=actor.actor_id,
                                cause=revision_id,
                                substate="superseded",
                                bump_lease=True,
                            )
                affected_downstream = self._propagate_upstream_invalidation(
                    project_id=project.project_id,
                    superseded_revision_id=effective_supersede,
                    new_revision_id=revision_id,
                    actor=actor.actor_id,
                )

            snapshot = self.vcs.read_snapshot(project, rev.target_branch)
            is_prod = rev.target_branch in project.production_branches
            now = self.clock.now()
            approved_rev = rev.model_copy(
                update={
                    "status": RevisionStatus.APPROVED,
                    "solo_mode": solo_mode,
                    "supersedes_revision_id": effective_supersede,
                }
            )
            self.repo.save_revision(approved_rev)

            approval = Approval(
                approval_id=_new_id("apr"),
                revision_id=revision_id,
                plan_id=rev.plan_id,
                approver=actor.actor_id,
                revision_digest=rev.content_digest,
                solo_mode=solo_mode,
                supersedes_revision_id=effective_supersede,
                approved_at=now,
            )
            self.repo.save_approval(approval)

            run = Run(
                run_id=_new_id("run"),
                project_id=project.project_id,
                plan_id=rev.plan_id,
                revision_id=revision_id,
                revision_digest=rev.content_digest,
                state=RunState.QUEUED,
                target_branch=rev.target_branch,
                target_baseline_sha=snapshot.base_sha,
                is_production_branch=is_prod,
                solo_mode=solo_mode,
                lease_epoch=1,
                budget_limits=rev.budget_limits.model_copy(deep=True),
                budget_usage=inherited_usage,
                policy_version=rev.policy_version,
                created_at=now,
                updated_at=now,
            )
            self.repo.save_run(run)
            self.repo.save_plan(
                plan.model_copy(update={"active_revision_id": revision_id, "updated_at": now}),
                expected_etag=plan.etag,
            )
            self._emit(
                event_type="RevisionApproved",
                project_id=project.project_id,
                aggregate_id=run.run_id,
                actor=actor.actor_id,
                cause=approval.approval_id,
                data={
                    "revision_id": revision_id,
                    "solo_mode": solo_mode,
                    "supersedes": effective_supersede,
                    "affected_downstream": affected_downstream,
                    "target_baseline_sha": snapshot.base_sha,
                },
            )
            return approval, run, affected_downstream

    # ------------------------------------------------------------------
    # M2/M3/M4/M5: Scheduling, Execution, Verification, Evidence Bundling
    # ------------------------------------------------------------------

    def _dependencies_ready_for_phase(
        self,
        revision: PlanRevision,
        *,
        require_all_merged: bool,
    ) -> tuple[bool, list[str]]:
        waiting: list[str] = []
        for dep in revision.dependencies:
            up_rev = self.repo.get_revision(dep.upstream_revision_id)
            if up_rev is None or up_rev.status == RevisionStatus.SUPERSEDED:
                waiting.append(dep.upstream_revision_id)
                continue
            up_run = self.repo.get_run_by_revision(dep.upstream_revision_id)
            if dep.kind == DependencyKind.MERGE_FIRST or require_all_merged:
                if up_run is None or up_run.state != RunState.MERGED:
                    waiting.append(dep.upstream_revision_id)
            else:
                if up_rev.status != RevisionStatus.APPROVED:
                    waiting.append(dep.upstream_revision_id)
        return len(waiting) == 0, waiting

    def _trip_budget_fuse(
        self,
        run: Run,
        violation: BudgetViolation,
        *,
        actor: str,
        cause: str = "",
    ) -> tuple[Run, ExceptionRecord]:
        return self._block_run_with_exception(
            run,
            root_cause=ExceptionRootCause.BUDGET_EXHAUSTED,
            scope_key=f"budget:{run.run_id}",
            summary=violation.summary,
            details=violation.to_dict(),
            recovery_condition="Authorized admin grants incremental budget or closes run",
            actor=actor,
            cause=cause,
            assigned_role=ActorRole.ADMIN,
        )

    def _record_and_guard_budget(
        self,
        run: Run,
        *,
        attempt_id: str,
        seq: int,
        actor: str,
        repair_rounds_delta: int = 0,
        infra_retries_delta: int = 0,
        wall_ms_delta: int = 0,
        tokens_delta: int = 0,
    ) -> tuple[Run, BudgetViolation | None]:
        updated, _, violation = record_budget_consumption(
            self.repo,
            run,
            attempt_id=attempt_id,
            seq=seq,
            recorded_at=self.clock.now(),
            repair_rounds_delta=repair_rounds_delta,
            infra_retries_delta=infra_retries_delta,
            wall_ms_delta=wall_ms_delta,
            tokens_delta=tokens_delta,
        )
        self.repo.save_run(updated)
        if violation is not None:
            blocked_run, _ = self._trip_budget_fuse(
                updated, violation, actor=actor, cause=attempt_id
            )
            return blocked_run, violation
        return updated, None

    def plan_and_start_run(self, run_id: str, *, actor: Actor | None = None) -> Run:
        """Transition Queued/Repair -> Running after verifying deps, budget, and TaskGraph."""
        actor_id = actor.actor_id if actor else "scheduler"
        with self.repo.transaction():
            run = self.repo.get_run(run_id)
            if run is None:
                raise NotFoundError(f"Run {run_id!r} not found")
            if run.state not in (RunState.QUEUED, RunState.REPAIR):
                raise StateTransitionError(
                    f"Run {run_id!r} must be Queued or Repair to start, got {run.state.value}"
                )
            rev = self.repo.get_revision(run.revision_id)
            assert rev is not None
            if rev.status != RevisionStatus.APPROVED:
                blocked, _ = self._block_run_with_exception(
                    run,
                    root_cause=ExceptionRootCause.DEPENDENCY_INVALIDATED,
                    scope_key=f"revision:{rev.revision_id}",
                    summary=f"Revision {rev.revision_id} is no longer Approved ({rev.status})",
                    details={"revision_id": rev.revision_id, "status": rev.status.value},
                    recovery_condition="Close superseded run",
                    actor=actor_id,
                )
                return blocked

            violation = evaluate_budget_limits(run.budget_limits, run.budget_usage)
            if violation is not None:
                blocked, _ = self._trip_budget_fuse(run, violation, actor=actor_id)
                return blocked

            ready, waiting = self._dependencies_ready_for_phase(rev, require_all_merged=False)
            if not ready:
                updated = run.model_copy(
                    update={"substate": f"waiting_upstream:{','.join(waiting)}"}
                )
                self.repo.save_run(updated)
                return updated

            graph = self.repo.get_task_graph(run.run_id)
            if graph is None:
                graph = self.agent.plan(run, rev)
                try:
                    validate_task_graph(graph, rev)
                except ProtectedPathViolationError as exc:
                    blocked, _ = self._block_run_with_exception(
                        run,
                        root_cause=ExceptionRootCause.TAMPER_DETECTED,
                        scope_key=f"tamper:{run.run_id}",
                        summary=exc.message,
                        details=exc.details,
                        recovery_condition="Reject tampering task graph and revise plan",
                        actor=actor_id,
                    )
                    self._emit(
                        event_type="SecurityTamperBlocked",
                        project_id=run.project_id,
                        aggregate_id=run.run_id,
                        actor=actor_id,
                        data=exc.details,
                    )
                    return blocked
                graph = graph.model_copy(update={"graph_digest": graph.compute_digest()})
                self.repo.save_task_graph(graph)
            else:
                # Reset failed/pending nodes when resuming from Repair
                reset_nodes = [
                    n.model_copy(update={"state": NodeState.PENDING})
                    if n.state != NodeState.SUCCEEDED
                    else n
                    for n in graph.nodes
                ]
                graph = graph.model_copy(update={"nodes": reset_nodes})
                self.repo.save_task_graph(graph)

            return self._transition_run(
                run,
                RunState.RUNNING,
                actor=actor_id,
                substate="executing_nodes",
            )

    def submit_attempt_writeback(
        self,
        *,
        attempt_id: str,
        lease_epoch: int,
        state: AttemptState,
        wall_ms: int = 0,
        tokens_used: int = 0,
        error: str | None = None,
    ) -> Attempt:
        """Persist an attempt writeback strictly guarded by WHERE attempt_id=? AND lease_epoch=?."""
        with self.repo.transaction():
            attempt = self.repo.get_attempt(attempt_id)
            if attempt is None:
                raise NotFoundError(f"Attempt {attempt_id!r} not found")
            run = self.repo.get_run(attempt.run_id)
            assert run is not None
            if (
                run.state in TERMINAL_STATES
                or run.lease_epoch != lease_epoch
                or attempt.lease_epoch != lease_epoch
            ):
                raise LeaseStaleError(
                    f"Rejected stale writeback for attempt {attempt_id!r}: "
                    f"writeback lease_epoch={lease_epoch}, current={run.lease_epoch}, "
                    f"run_state={run.state.value}",
                    details={
                        "attempt_id": attempt_id,
                        "writeback_lease_epoch": lease_epoch,
                        "current_lease_epoch": run.lease_epoch,
                        "run_state": run.state.value,
                    },
                )
            updated = attempt.model_copy(
                update={
                    "state": state,
                    "wall_ms": wall_ms,
                    "tokens_used": tokens_used,
                    "error": error,
                    "ended_at": self.clock.now(),
                }
            )
            self.repo.save_attempt(updated, expected_lease_epoch=lease_epoch)
            return updated

    def drive_run(self, run_id: str, *, actor: Actor | None = None, max_cycles: int = 10) -> Run:
        """Execute a run forward until it reaches Ready, Blocked, Merged, Closed, or waiting."""
        actor_id = actor.actor_id if actor else "scheduler"
        for _ in range(max_cycles):
            run = self.repo.get_run(run_id)
            if run is None:
                raise NotFoundError(f"Run {run_id!r} not found")
            if run.state in (
                RunState.READY,
                RunState.ACCEPTED,
                RunState.MERGED,
                RunState.BLOCKED,
                RunState.CLOSED,
            ):
                return run
            if run.state in (RunState.QUEUED, RunState.REPAIR):
                run = self.plan_and_start_run(run_id, actor=actor)
                if run.state != RunState.RUNNING:
                    return run
            if run.state == RunState.RUNNING:
                run = self._execute_nodes_phase(run.run_id, actor_id=actor_id)
                if run.state != RunState.CHECKING:
                    if run.state == RunState.REPAIR:
                        continue
                    return run
            if run.state == RunState.CHECKING:
                run = self._checking_phase(run.run_id, actor_id=actor_id)
                if run.state == RunState.REPAIR:
                    continue
                return run
        final = self.repo.get_run(run_id)
        assert final is not None
        return final

    def _execute_nodes_phase(self, run_id: str, *, actor_id: str) -> Run:
        run = self.repo.get_run(run_id)
        assert run is not None
        rev = self.repo.get_revision(run.revision_id)
        graph = self.repo.get_task_graph(run.run_id)
        assert rev is not None and graph is not None

        nodes_by_id: dict[str, TaskNode] = {n.node_id: n for n in graph.nodes}
        patch_parts: list[bytes] = []

        while True:
            pending = [n for n in nodes_by_id.values() if n.state == NodeState.PENDING]
            if not pending:
                break
            ready_nodes = [
                n
                for n in sorted(pending, key=lambda x: x.node_id)
                if all(nodes_by_id[d].state == NodeState.SUCCEEDED for d in n.depends_on)
            ]
            if not ready_nodes:
                break

            for node in ready_nodes:
                run = self.repo.get_run(run_id)
                assert run is not None
                if run.state != RunState.RUNNING:
                    return run

                # Attempt execution (with bounded infra retry loop)
                while True:
                    existing_attempts = [
                        a for a in self.repo.list_attempts(run.run_id) if a.node_id == node.node_id
                    ]
                    attempt_seq = len(existing_attempts) + 1
                    attempt = Attempt(
                        attempt_id=_new_id("att"),
                        run_id=run.run_id,
                        node_id=node.node_id,
                        attempt_seq=attempt_seq,
                        lease_epoch=run.lease_epoch,
                        agent_adapter=self.agent.adapter_name,
                        session_id=_new_id("devsess"),
                        state=AttemptState.RUNNING,
                        started_at=self.clock.now(),
                    )
                    with self.repo.transaction():
                        self.repo.save_attempt(attempt)

                    result = self.agent.start(run, rev, node, attempt)

                    with self.repo.transaction():
                        # Refresh run to verify lease_epoch hasn't changed while executing
                        current_run = self.repo.get_run(run.run_id)
                        assert current_run is not None
                        if current_run.lease_epoch != attempt.lease_epoch:
                            raise LeaseStaleError(
                                f"Lease expired during attempt {attempt.attempt_id}"
                            )

                        # Record wall clock & tokens idempotently
                        current_run, violation = self._record_and_guard_budget(
                            current_run,
                            attempt_id=attempt.attempt_id,
                            seq=1,
                            actor=actor_id,
                            wall_ms_delta=result.wall_ms,
                            tokens_delta=result.tokens_used,
                        )

                        if result.timed_out or violation is not None:
                            final_attempt = attempt.model_copy(
                                update={
                                    "state": AttemptState.TIMED_OUT
                                    if result.timed_out
                                    else AttemptState.FAILED,
                                    "wall_ms": result.wall_ms,
                                    "tokens_used": result.tokens_used,
                                    "error": result.error
                                    or (violation.summary if violation else "timeout"),
                                    "ended_at": self.clock.now(),
                                }
                            )
                            self.repo.save_attempt(
                                final_attempt, expected_lease_epoch=attempt.lease_epoch
                            )
                            if violation is None:
                                timeout_violation = BudgetViolation(
                                    dimension="attempt_wall_ms",
                                    limit=current_run.budget_limits.max_attempt_wall_ms,
                                    actual=max(
                                        result.wall_ms,
                                        current_run.budget_limits.max_attempt_wall_ms + 1,
                                    ),
                                    summary="Agent attempt timed out",
                                )
                                current_run, _ = self._trip_budget_fuse(
                                    current_run,
                                    timeout_violation,
                                    actor=actor_id,
                                    cause=attempt.attempt_id,
                                )
                            return current_run

                        if result.infra_failure:
                            final_attempt = attempt.model_copy(
                                update={
                                    "state": AttemptState.FAILED,
                                    "wall_ms": result.wall_ms,
                                    "tokens_used": result.tokens_used,
                                    "error": result.error or "infra_failure",
                                    "ended_at": self.clock.now(),
                                }
                            )
                            self.repo.save_attempt(
                                final_attempt, expected_lease_epoch=attempt.lease_epoch
                            )
                            current_run, infra_violation = self._record_and_guard_budget(
                                current_run,
                                attempt_id=attempt.attempt_id,
                                seq=2,
                                actor=actor_id,
                                infra_retries_delta=1,
                            )
                            if infra_violation is not None:
                                return current_run
                            run = current_run
                            # Retry infra failure once within budget
                            continue

                        # Anti-tamper patch path verification (Contract 1, 2, 3)
                        try:
                            norm_paths = validate_patch_paths(
                                result.changed_paths,
                                node.write_paths,
                                rev.protected_paths,
                                symlinks=result.symlinks,
                            )
                        except ProtectedPathViolationError as exc:
                            rejected = attempt.model_copy(
                                update={
                                    "state": AttemptState.REJECTED,
                                    "wall_ms": result.wall_ms,
                                    "tokens_used": result.tokens_used,
                                    "changed_paths": list(result.changed_paths),
                                    "error": exc.message,
                                    "ended_at": self.clock.now(),
                                }
                            )
                            self.repo.save_attempt(
                                rejected, expected_lease_epoch=attempt.lease_epoch
                            )
                            blocked, _ = self._block_run_with_exception(
                                current_run,
                                root_cause=ExceptionRootCause.TAMPER_DETECTED,
                                scope_key=f"tamper:{current_run.run_id}",
                                summary=exc.message,
                                details=exc.details,
                                recovery_condition="Remove unauthorized path mutation and re-run",
                                actor=actor_id,
                                cause=attempt.attempt_id,
                            )
                            self._emit(
                                event_type="SecurityTamperBlocked",
                                project_id=current_run.project_id,
                                aggregate_id=current_run.run_id,
                                actor=actor_id,
                                cause=attempt.attempt_id,
                                data=exc.details,
                            )
                            return blocked

                        if not result.succeeded:
                            failed_att = attempt.model_copy(
                                update={
                                    "state": AttemptState.FAILED,
                                    "wall_ms": result.wall_ms,
                                    "tokens_used": result.tokens_used,
                                    "error": result.error or "code_defect",
                                    "ended_at": self.clock.now(),
                                }
                            )
                            self.repo.save_attempt(
                                failed_att, expected_lease_epoch=attempt.lease_epoch
                            )
                            current_run, repair_violation = self._record_and_guard_budget(
                                current_run,
                                attempt_id=attempt.attempt_id,
                                seq=3,
                                actor=actor_id,
                                repair_rounds_delta=1,
                            )
                            if repair_violation is not None:
                                return current_run
                            return self._transition_run(
                                current_run,
                                RunState.REPAIR,
                                actor=actor_id,
                                cause=attempt.attempt_id,
                                substate="auto_repair",
                                bump_lease=True,
                            )

                        # Node succeeded! Store patch in content-addressed object store.
                        patch_bytes = result.patch_bytes or (
                            f"diff --git a/{norm_paths[0] if norm_paths else 'noop'}\n".encode()
                        )
                        patch_digest = self.object_store.put(patch_bytes, "text/x-diff")
                        patch_parts.append(patch_bytes)

                        ok_att = attempt.model_copy(
                            update={
                                "state": AttemptState.SUCCEEDED,
                                "wall_ms": result.wall_ms,
                                "tokens_used": result.tokens_used,
                                "patch_digest": patch_digest,
                                "changed_paths": norm_paths,
                                "ended_at": self.clock.now(),
                            }
                        )
                        self.repo.save_attempt(ok_att, expected_lease_epoch=attempt.lease_epoch)
                        nodes_by_id[node.node_id] = node.model_copy(
                            update={"state": NodeState.SUCCEEDED}
                        )
                        updated_graph = graph.model_copy(
                            update={"nodes": list(nodes_by_id.values())}
                        )
                        self.repo.save_task_graph(updated_graph)
                        graph = updated_graph
                        run = current_run
                        break

        # All nodes succeeded; verify upstream contract dependencies are merged before Checking
        with self.repo.transaction():
            run = self.repo.get_run(run_id)
            assert run is not None
            all_merged, waiting = self._dependencies_ready_for_phase(rev, require_all_merged=True)
            if not all_merged:
                updated = run.model_copy(
                    update={"substate": f"waiting_upstream_merge:{','.join(waiting)}"}
                )
                self.repo.save_run(updated)
                return updated
            return self._transition_run(
                run,
                RunState.CHECKING,
                actor=actor_id,
                substate="verifying",
            )

    def _checking_phase(self, run_id: str, *, actor_id: str) -> Run:
        run = self.repo.get_run(run_id)
        assert run is not None
        project = self.repo.get_project(run.project_id)
        rev = self.repo.get_revision(run.revision_id)
        graph = self.repo.get_task_graph(run.run_id)
        assert project is not None and rev is not None and graph is not None

        attempts = [
            a for a in self.repo.list_attempts(run.run_id) if a.state == AttemptState.SUCCEEDED
        ]
        dev_sessions = {a.session_id for a in attempts}
        dev_actors = {a.agent_adapter for a in attempts}
        dev_actors.add(rev.author)

        combined_patch = b"\n".join(
            self.object_store.get(a.patch_digest) for a in attempts if a.patch_digest
        )
        if not combined_patch:
            combined_patch = b"# empty patch\n"
        patch_digest = self.object_store.put(combined_patch, "text/x-diff")

        snapshot = self.vcs.read_snapshot(project, run.target_branch)
        base_sha = snapshot.base_sha
        head_sha = sha256_canonical({"base": base_sha, "patch": patch_digest, "run": run.run_id})[
            7:47
        ]
        local_merge_tree_sha = sha256_canonical(
            {"base": base_sha, "head": head_sha, "patch": patch_digest}
        )[7:47]

        candidate = Candidate(
            candidate_id=_new_id("cand"),
            run_id=run.run_id,
            revision_id=rev.revision_id,
            head_sha=head_sha,
            base_sha=base_sha,
            local_merge_tree_sha=local_merge_tree_sha,
            patch_digest=patch_digest,
            branch_name=f"planferry/{run.plan_id}/{run.run_id}",
            created_at=self.clock.now(),
        )

        # M4 deterministic verification + fresh read-only independent review
        ver_res = self.verifier.verify(run, rev, candidate, combined_patch)
        rev_res = self.verifier.review(
            run, rev, candidate, combined_patch, dev_sessions, dev_actors
        )

        with self.repo.transaction():
            run = self.repo.get_run(run_id)
            assert run is not None
            if run.state != RunState.CHECKING:
                return run

            # Update baseline if it moved before verification
            if run.target_baseline_sha != base_sha:
                self._invalidate_run_artifacts(run, "target_baseline_moved")
                run = run.model_copy(update={"target_baseline_sha": base_sha})
                self.repo.save_run(run)

            # Hard guard 1: protected paths intact in clean verify worktree
            if not ver_res.protected_paths_intact:
                blocked, _ = self._block_run_with_exception(
                    run,
                    root_cause=ExceptionRootCause.TAMPER_DETECTED,
                    scope_key=f"tamper:{run.run_id}",
                    summary="Protected path hash mismatch detected during M4 clean verification",
                    details={"candidate_id": candidate.candidate_id},
                    recovery_condition=(
                        "Inspect candidate patch and reject protected path modification"
                    ),
                    actor=actor_id,
                )
                return blocked

            # Hard guard 2: anti-self-review (independent session & actor)
            if rev_res.reviewer_session_id in dev_sessions or rev_res.reviewer_id in dev_actors:
                blocked, _ = self._block_run_with_exception(
                    run,
                    root_cause=ExceptionRootCause.AUTH_DENIED,
                    scope_key=f"self_review:{run.run_id}",
                    summary=(
                        f"Independent review violation: reviewer {rev_res.reviewer_id!r} / "
                        f"session {rev_res.reviewer_session_id!r} collided with developer"
                    ),
                    details={
                        "reviewer_id": rev_res.reviewer_id,
                        "reviewer_session_id": rev_res.reviewer_session_id,
                    },
                    recovery_condition="Run review in a fresh independent read-only session",
                    actor=actor_id,
                )
                return blocked

            # Hard guard 3: deterministic tests & non-blocking review must pass
            if not ver_res.passed or not rev_res.passed or rev_res.blocking_findings:
                check_att_id = f"check-{candidate.candidate_id}"
                run, repair_violation = self._record_and_guard_budget(
                    run,
                    attempt_id=check_att_id,
                    seq=1,
                    actor=actor_id,
                    repair_rounds_delta=1,
                )
                if repair_violation is not None:
                    return run
                return self._transition_run(
                    run,
                    RunState.REPAIR,
                    actor=actor_id,
                    cause=candidate.candidate_id,
                    substate="verification_failed",
                    bump_lease=True,
                    event_data={
                        "tests_passed": ver_res.passed,
                        "review_passed": rev_res.passed,
                        "blocking_findings": rev_res.blocking_findings,
                    },
                )

            # Publish candidate via M6 (idempotent key persisted before remote call)
            pub_res = self.vcs.publish_candidate(
                idempotency_key=f"pub:{run.run_id}:{candidate.candidate_id}",
                project=project,
                run=run,
                candidate=candidate,
                patch_bytes=combined_patch,
            )
            candidate = candidate.model_copy(
                update={
                    "head_sha": pub_res.head_sha,
                    "base_sha": pub_res.base_sha,
                    "branch_name": pub_res.branch_name,
                    "pr_ref": pub_res.change_id,
                    "remote_merge_tree_sha": pub_res.remote_merge_tree_sha,
                }
            )
            self.repo.save_candidate(candidate)

            test_log_digest = self.object_store.put(
                ver_res.test_log or b"tests passed\n", "text/plain"
            )
            review_log_digest = self.object_store.put(
                rev_res.review_log or b"review passed\n", "text/plain"
            )
            merge_tree_digest = self.object_store.put(
                candidate.local_merge_tree_sha.encode("utf-8"), "text/plain"
            )

            items: list[EvidenceItem] = []
            for clause in rev.clauses:
                for kind, obj_digest, summary in (
                    ("diff", patch_digest, f"Pure diff for {clause.clause_id}"),
                    ("test", test_log_digest, ver_res.summary or "Deterministic tests passed"),
                    ("review", review_log_digest, rev_res.summary or "Independent review passed"),
                    ("merge_tree", merge_tree_digest, candidate.local_merge_tree_sha),
                ):
                    sig = sha256_bytes(
                        f"{candidate.candidate_id}:{clause.clause_id}:{kind}:{obj_digest}".encode()
                    )
                    items.append(
                        EvidenceItem(
                            evidence_id=_new_id("evi"),
                            clause_id=clause.clause_id,
                            kind=kind,
                            object_digest=obj_digest,
                            signature=sig,
                            summary=summary,
                            passed=True,
                        )
                    )

            # Preserve historical return decisions across re-bundles (R09)
            prior_returns: list[dict[str, Any]] = []
            for old_bundle in self.repo.list_bundles(run.run_id):
                for dec in self.repo.list_decisions(old_bundle.bundle_id):
                    if dec.action == DecisionAction.RETURN:
                        prior_returns.append(dec.model_dump(mode="json"))

            quad = EvidenceQuad(
                plan_version=rev.content_digest,
                candidate_commit=candidate.head_sha,
                target_baseline=candidate.base_sha,
                verifier_version=ver_res.verifier_version,
            )
            bundle = EvidenceBundle(
                bundle_id=_new_id("bnd"),
                run_id=run.run_id,
                candidate_id=candidate.candidate_id,
                quad=quad,
                protected_paths=list(rev.protected_paths),
                verify_commands=list(rev.verify_commands),
                task_graph_digest=graph.graph_digest,
                local_merge_tree_sha=candidate.local_merge_tree_sha,
                remote_merge_tree_sha=candidate.remote_merge_tree_sha,
                runtime_fingerprint=ver_res.runtime_fingerprint,
                policy_version=rev.policy_version,
                reviewer_id=rev_res.reviewer_id,
                reviewer_session_id=rev_res.reviewer_session_id,
                review_passed=True,
                tests_passed=True,
                items=items,
                prior_returns=prior_returns,
                created_at=self.clock.now(),
            )
            bundle = bundle.model_copy(update={"bundle_digest": bundle.compute_digest()})
            self.repo.save_bundle(bundle)

            # Best-effort M6 publishSummary (never mutates main state machine on failure)
            if candidate.pr_ref:
                try:
                    self.vcs.publish_summary(
                        project=project,
                        change_id=candidate.pr_ref,
                        summary_markdown=(
                            f"Bundle `{bundle.bundle_id}` ready (`{bundle.bundle_digest}`)"
                        ),
                    )
                except Exception:
                    self._emit(
                        event_type="SummaryPublishWarning",
                        project_id=run.project_id,
                        aggregate_id=run.run_id,
                        actor=actor_id,
                        data={"bundle_id": bundle.bundle_id},
                    )

            return self._transition_run(
                run,
                RunState.READY,
                actor=actor_id,
                cause=bundle.bundle_id,
                substate="awaiting_acceptance",
                updates={
                    "active_candidate_id": candidate.candidate_id,
                    "active_bundle_id": bundle.bundle_id,
                    "target_baseline_sha": candidate.base_sha,
                },
                event_type="BundleReady",
                event_data={
                    "bundle_id": bundle.bundle_id,
                    "bundle_digest": bundle.bundle_digest,
                    "candidate_id": candidate.candidate_id,
                },
            )

    # ------------------------------------------------------------------
    # Baseline Drift / Target Movement Invalidation Propagation
    # ------------------------------------------------------------------

    def notify_target_moved(
        self,
        *,
        project_id: str,
        target_branch: str,
        new_base_sha: str,
        actor: str = "vcs-poller",
    ) -> list[str]:
        """Invalidate old candidates/bundles when target baseline drifts (R08 / R10 / C02)."""
        affected: list[str] = []
        with self.repo.transaction():
            for run in self.repo.list_runs(project_id):
                if run.target_branch != target_branch:
                    continue
                if run.state in TERMINAL_STATES:
                    continue
                if run.target_baseline_sha == new_base_sha:
                    continue
                self._invalidate_run_artifacts(run, f"target_baseline_moved:{new_base_sha}")
                affected.append(run.run_id)
                if run.state in (RunState.READY, RunState.ACCEPTED) and not run.remote_pending:
                    self._transition_run(
                        run,
                        RunState.CHECKING,
                        actor=actor,
                        substate="reverify_baseline_drift",
                        bump_lease=True,
                        updates={"target_baseline_sha": new_base_sha},
                        event_type="BaselineDrifted",
                        event_data={
                            "old_base_sha": run.target_baseline_sha,
                            "new_base_sha": new_base_sha,
                        },
                    )
                else:
                    self.repo.save_run(
                        run.model_copy(
                            update={
                                "target_baseline_sha": new_base_sha,
                                "updated_at": self.clock.now(),
                            }
                        )
                    )
                    self._emit(
                        event_type="BaselineDrifted",
                        project_id=project_id,
                        aggregate_id=run.run_id,
                        actor=actor,
                        data={
                            "old_base_sha": run.target_baseline_sha,
                            "new_base_sha": new_base_sha,
                        },
                    )
        return affected

    # ------------------------------------------------------------------
    # M5 / M6: Acceptance Decisions, Two-Tier Merge Gate, Reconciliation
    # ------------------------------------------------------------------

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
        if snapshot.head_sha and snapshot.head_sha != bundle.quad.candidate_commit:
            return False, f"candidate_head_changed:{snapshot.head_sha}"
        for check in snapshot.checks:
            if check.required and (
                check.status != "passed" or check.commit_sha != bundle.quad.candidate_commit
            ):
                return False, f"required_check_not_passed:{check.name}:{check.status}"
        if snapshot.approvals and any(
            a.state in ("dismissed", "changes_requested") for a in snapshot.approvals
        ):
            return False, "native_approval_revoked"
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
            if not run.solo_mode:
                if rev.designated_acceptor and actor.actor_id != rev.designated_acceptor:
                    raise ForbiddenError(
                        f"Only designated acceptor {rev.designated_acceptor!r} may decide bundle",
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
            live_snapshot = self.vcs.read_snapshot(project, run.target_branch, cand.pr_ref)
            if live_snapshot.base_sha != bundle.quad.target_baseline:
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
                raise EvidenceInvalidError(
                    f"Target baseline moved from {bundle.quad.target_baseline} to "
                    f"{live_snapshot.base_sha}; old bundle invalidated",
                    details={
                        "bundle_baseline": bundle.quad.target_baseline,
                        "live_baseline": live_snapshot.base_sha,
                    },
                )

            expected_quad = EvidenceQuad(
                plan_version=rev.content_digest,
                candidate_commit=cand.head_sha,
                target_baseline=live_snapshot.base_sha,
                verifier_version=bundle.quad.verifier_version,
            )
            verify_evidence_quad(bundle, expected_quad, self.object_store)

            now = self.clock.now()
            if action == DecisionAction.RETURN:
                target_clauses = list(clauses or [])
                if not target_clauses or not reason.strip():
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

            caps = self.vcs.capabilities(project, run.target_branch)
            tier = self.effective_merge_tier(project, run, caps)
            idempotency_key = f"merge:{run.run_id}:{bundle.bundle_id}"

            intent = MergeIntent(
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
                self._invalidate_run_artifacts(run, gate_reason)
                intent = intent.model_copy(
                    update={"state": MergeIntentState.REJECTED, "error": gate_reason}
                )
                self.repo.save_merge_intent(intent)
                run = self._transition_run(
                    run,
                    RunState.CHECKING,
                    actor="merge-gate",
                    cause=intent.intent_id,
                    substate=gate_reason,
                    bump_lease=True,
                )
                return decision, run, intent

            # Lock remote_pending before calling VCS enqueue
            run = run.model_copy(update={"remote_pending": True, "updated_at": self.clock.now()})
            self.repo.save_run(run)

            enq = self.vcs.enqueue(
                idempotency_key=idempotency_key,
                project=project,
                intent=intent,
                merge_tier=tier,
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
                actor=actor.actor_id,
            )
            return decision, run, intent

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
            # Mandatory post-merge lookup tree verification (docs/architecture.md)
            lookup = self.vcs.lookup(project=project, intent=intent)
            return self._apply_lookup_result(run=run, intent=intent, lookup=lookup, actor=actor)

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
        if lookup.status == "merged":
            # Verify merge tree matches expected local_merge_tree_sha!
            if (
                lookup.actual_merge_tree_sha
                and lookup.actual_merge_tree_sha != intent.expected_merge_tree_sha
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
                    "actual_merge_tree_sha": lookup.actual_merge_tree_sha
                    or intent.expected_merge_tree_sha,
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

        if lookup.status == "not_executed":
            intent = intent.model_copy(
                update={
                    "state": MergeIntentState.REJECTED,
                    "error": lookup.reason,
                    "updated_at": now,
                }
            )
            self.repo.save_merge_intent(intent)
            if run.substate == "waiting_remote_verdict":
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
        """Crash-recovery / 202 / manual-merge reconciliation (lookup first, never blind retry)."""
        actor_id = actor.actor_id if actor else "reconciler"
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
            if latest.state in (MergeIntentState.MERGED, MergeIntentState.CANCELLED):
                return run
            lookup = self.vcs.lookup(project=project, intent=latest)
            _, run = self._apply_lookup_result(
                run=run, intent=latest, lookup=lookup, actor=actor_id
            )
            return run

    def cancel_run(self, run_id: str, *, reason: str, actor: Actor) -> Run:
        """Withdraw/cancel a run. Honors 'waiting_remote_verdict' if remote request in flight."""
        with self.repo.transaction():
            run = self.repo.get_run(run_id)
            if run is None:
                raise NotFoundError(f"Run {run_id!r} not found")
            if run.state in TERMINAL_STATES:
                raise StateTransitionError(f"Run {run_id!r} is already terminal ({run.state})")
            if run.remote_pending:
                updated = run.model_copy(
                    update={
                        "substate": "waiting_remote_verdict",
                        "updated_at": self.clock.now(),
                    }
                )
                self.repo.save_run(updated)
                self._emit(
                    event_type="RunCancelDeferred",
                    project_id=run.project_id,
                    aggregate_id=run.run_id,
                    actor=actor.actor_id,
                    data={"reason": reason, "status": "waiting_remote_verdict"},
                )
                return updated

            if run.state != RunState.BLOCKED:
                run = self._transition_run(
                    run,
                    RunState.BLOCKED,
                    actor=actor.actor_id,
                    substate="cancelling",
                    bump_lease=True,
                )
            return self._transition_run(
                run,
                RunState.CLOSED,
                actor=actor.actor_id,
                substate="cancelled",
                bump_lease=True,
                event_data={"reason": reason},
            )

    def resolve_exception(
        self,
        *,
        exception_id: str,
        actor: Actor,
        note: str,
        action: str = "requeue",
        budget_increment: dict[str, Any] | None = None,
    ) -> tuple[ExceptionRecord, Run]:
        """Resolve an open exception; strictly enforces admin or solo-mode authority (R11)."""
        with self.repo.transaction():
            exc = self.repo.get_exception(exception_id)
            if exc is None:
                raise NotFoundError(f"Exception {exception_id!r} not found")
            run = self.repo.get_run(exc.run_id)
            if run is None:
                raise NotFoundError(f"Run {exc.run_id!r} not found")

            is_authorized = actor.role == ActorRole.ADMIN or (
                run.solo_mode and actor.role in (ActorRole.SOLO, ActorRole.ADMIN)
            )
            if not is_authorized:
                raise ForbiddenError(
                    f"Actor {actor.actor_id!r} with role {actor.role.value!r} cannot resolve "
                    f"exception {exception_id!r}",
                    details={"actor": actor.actor_id, "role": actor.role.value},
                )
            if exc.state != ExceptionState.OPEN:
                raise StateTransitionError(f"Exception {exception_id!r} is already {exc.state}")

            now = self.clock.now()
            resolved_exc = exc.model_copy(
                update={
                    "state": ExceptionState.RESOLVED,
                    "resolved_by": actor.actor_id,
                    "resolution_note": note,
                    "budget_increment": budget_increment,
                    "resolved_at": now,
                }
            )
            self.repo.save_exception(resolved_exc)

            new_limits = (
                apply_budget_increment(run.budget_limits, budget_increment)
                if budget_increment
                else run.budget_limits
            )

            if run.state == RunState.BLOCKED:
                target = RunState.CLOSED if action == "close" else RunState.QUEUED
                run = self._transition_run(
                    run,
                    target,
                    actor=actor.actor_id,
                    cause=exception_id,
                    substate="exception_resolved",
                    bump_lease=True,
                    updates={"budget_limits": new_limits},
                    event_type="ExceptionResolved",
                    event_data={
                        "exception_id": exception_id,
                        "action": action,
                        "budget_increment": budget_increment,
                    },
                )
            return resolved_exc, run

    # ------------------------------------------------------------------
    # M8: Harness Metrics & Experiment Skeleton
    # ------------------------------------------------------------------

    def compute_harness_metrics(self, project_id: str | None = None) -> dict[str, Any]:
        """Recompute all 5 Harness metric groups from deduplicated outbox events (R15)."""
        events = self.repo.list_events(after_seq=0, project_id=project_id, limit=100_000)
        seen_ids: set[str] = set()
        deduped: list[HarnessEvent] = []
        for ev in events:
            if ev.id not in seen_ids:
                seen_ids.add(ev.id)
                deduped.append(ev)

        runs = self.repo.list_runs(project_id=project_id)
        terminal_non_cancelled = [
            r
            for r in runs
            if r.state == RunState.MERGED
            or (r.state == RunState.CLOSED and r.substate != "cancelled")
        ]
        cancelled = [r for r in runs if r.state == RunState.CLOSED and r.substate == "cancelled"]
        in_progress = [r for r in runs if r.state not in TERMINAL_STATES]

        human_actions = sum(
            1 for ev in deduped if ev.type in ("BundleReturned", "ExceptionResolved")
        )
        first_decisions: dict[str, str] = {}
        for ev in deduped:
            if (
                ev.type in ("BundleAccepted", "BundleReturned")
                and ev.aggregate not in first_decisions
            ):
                first_decisions[ev.aggregate] = ev.type

        first_pass_total = len(first_decisions)
        first_pass_accepted = sum(1 for t in first_decisions.values() if t == "BundleAccepted")

        cycle_ms = [
            int((r.updated_at - r.created_at).total_seconds() * 1000)
            for r in terminal_non_cancelled
        ]
        total_tokens = sum(r.budget_usage.total_tokens for r in runs)
        total_wall_ms = sum(r.budget_usage.total_wall_ms for r in runs)
        total_repairs = sum(r.budget_usage.repair_rounds_used for r in runs)

        return {
            "event_count": len(deduped),
            "sample_size": len(terminal_non_cancelled),
            "in_progress": len(in_progress),
            "cancelled": len(cancelled),
            "human_coordination_avg": (
                round(human_actions / len(terminal_non_cancelled), 4)
                if terminal_non_cancelled
                else None
            ),
            "first_pass_acceptance_rate": (
                round(first_pass_accepted / first_pass_total, 4) if first_pass_total else None
            ),
            "cycle_time_ms_median": (statistics.median(cycle_ms) if cycle_ms else None),
            "total_repair_rounds": total_repairs,
            "total_tokens": total_tokens,
            "total_wall_ms": total_wall_ms,
        }

    def propose_experiment(
        self,
        *,
        project_id: str,
        hypothesis: str,
        baseline_policy: str,
        candidate_policy: str,
        stop_condition: str,
        rollback_policy: str,
        actor: Actor,
    ) -> ExperimentRecord:
        if any(
            forbidden in hypothesis.lower()
            for forbidden in ("bypass protection", "raise budget", "skip m4", "disable review")
        ):
            raise GateBlockedError(
                "Harness proposal may not modify permissions, budget caps, or repository gates"
            )
        now = self.clock.now()
        exp = ExperimentRecord(
            experiment_id=_new_id("exp"),
            project_id=project_id,
            hypothesis=hypothesis,
            baseline_policy=baseline_policy,
            candidate_policy=candidate_policy,
            stop_condition=stop_condition,
            rollback_policy=rollback_policy,
            state=ExperimentState.PROPOSED,
            created_at=now,
            updated_at=now,
        )
        with self.repo.transaction():
            self.repo.save_experiment(exp)
            self._emit(
                event_type="ExperimentProposed",
                project_id=project_id,
                aggregate_id=exp.experiment_id,
                actor=actor.actor_id,
                data={"baseline": baseline_policy, "candidate": candidate_policy},
            )
        return exp
