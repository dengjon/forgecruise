"""ForgeCruise planning operations."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from forgecruise.canonical import sha256_canonical
from forgecruise.errors import (
    EvidenceInvalidError,
    ForbiddenError,
    GateBlockedError,
    NotFoundError,
    OptimisticLockError,
    SelfApprovalError,
    StateTransitionError,
    ValidationError,
)
from forgecruise.git_native import sync_file
from forgecruise.invariants import (
    detect_graph_cycle,
    normalize_repo_path,
)
from forgecruise.models import (
    DEFAULT_PROTECTED_PATHS,
    LEGACY_PLAN_DIR,
    Actor,
    ActorRole,
    Approval,
    BudgetUsage,
    ExceptionRootCause,
    ExperimentState,
    MergeIntentState,
    Plan,
    PlanDraft,
    PlanRevision,
    Project,
    ReviewComment,
    RevisionStatus,
    Run,
    RunState,
)
from forgecruise.state import TERMINAL_STATES, _new_id


class Planning:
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
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,120}", plan_id):
                raise ValidationError("Invalid plan ID")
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
        project = self.repo.get_project(project_id)
        if not project:
            raise NotFoundError("Project missing")
        plan_id, _, file_etag, draft = sync_file(project, file_path)
        with self.repo.transaction():
            existing = self.repo.get_plan(plan_id)
            if existing is None:
                author = actor
                return self.create_plan(
                    project_id=project_id,
                    plan_id=plan_id,
                    draft=draft,
                    actor=author,
                )
            if existing.project_id != project_id or file_etag != existing.etag:
                raise OptimisticLockError("Plan index and file versions differ")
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
        written = sync_file(self.repo.get_project(plan.project_id), file_path, plan=plan)
        self._emit(
            event_type="PlanExported",
            project_id=plan.project_id,
            aggregate_id=plan_id,
            actor="sync",
            data={"etag": plan.etag},
        )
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
            if actor.actor_id != comment.author and actor.role != ActorRole.ADMIN:
                raise ForbiddenError("Only reviewer or administrator may resolve comment")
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
            if (
                len(set(c.clause_id for c in draft.clauses)) != len(draft.clauses)
                or any(not c.clause_id.strip() for c in draft.clauses)
                or any(not x.strip() for x in draft.verify_commands)
                or len(set(draft.verify_commands)) != len(draft.verify_commands)
            ):
                raise ValidationError("Expected unique clauses and verification commands")
            protected = list(
                dict.fromkeys(
                    normalize_repo_path(path)
                    for path in [*DEFAULT_PROTECTED_PATHS, *draft.protected_paths]
                )
            )
            if self.repo.get_project(plan.project_id).sync_dir == LEGACY_PLAN_DIR:
                legacy_root = LEGACY_PLAN_DIR.split("/")[0] + "/"
                if legacy_root not in protected:
                    protected.append(legacy_root)
            for path in draft.approved_paths:
                if (
                    normalize_repo_path(path) != path
                    or path.endswith("/")
                    or any(c in path for c in "*?[")
                    or not any(
                        path.startswith(root.rstrip("/") + "/") or path == root
                        for root in protected
                    )
                ):
                    raise ValidationError("Protected grants require exact file paths")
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
                if (
                    up_rev.project_id != plan.project_id
                    or up_rev.contract_digest != dep.contract_digest
                ):
                    raise ValidationError("Upstream contract mismatch")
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
                protected_paths=protected,
                approved_paths=draft.approved_paths,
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
        if not run.remote_pending and run.state == RunState.ACCEPTED:
            for intent in self.repo.list_merge_intents(run.run_id):
                if intent.state == MergeIntentState.PENDING:
                    self.repo.save_merge_intent(
                        intent.model_copy(
                            update={
                                "state": MergeIntentState.CANCELLED,
                                "error": reason,
                                "updated_at": self.clock.now(),
                            }
                        )
                    )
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
                            "cancel_requested": True,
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

    def grant_paths(self, revision_id, paths, actor):
        with self.repo.transaction():
            rev = self.repo.get_revision(revision_id)
            if (
                not rev
                or rev.status != RevisionStatus.PROPOSED
                or not paths
                or sorted(paths) != sorted(rev.approved_paths)
            ):
                raise ValidationError("Path grant must match a pending revision exactly")
            if actor.role != ActorRole.ADMIN:
                raise ForbiddenError("Administrator required")
            self.repo.execute(
                "INSERT OR REPLACE INTO path_grants VALUES(?,?,?)",
                (revision_id, rev.content_digest, actor.actor_id),
            )
            self._emit(
                event_type="PathsApproved",
                actor=actor.actor_id,
                project_id=rev.project_id,
                aggregate_id=revision_id,
                data={"paths": paths},
            )
            return {"paths": paths}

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
        source = self.repo.get_revision(revision_id)
        if not source:
            raise NotFoundError("Revision not found")
        snapshot = self.vcs.read_snapshot(
            self.repo.get_project(source.project_id), source.target_branch
        )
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
                if not project.solo_mode_allowed or actor.actor_id != rev.author:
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
                if (
                    rev.status != RevisionStatus.APPROVED
                    or existing_run.solo_mode != solo_mode
                    or approvals[0].approver != actor.actor_id
                ):
                    raise StateTransitionError("Version already decided")
                return approvals[0], existing_run, []

            if rev.status in (RevisionStatus.SUPERSEDED, RevisionStatus.WITHDRAWN):
                raise StateTransitionError(
                    f"Cannot approve revision {revision_id} in status {rev.status.value}"
                )

            if rev.content_digest != rev.compute_content_digest():
                raise EvidenceInvalidError("Revision integrity failure")
            if not solo_mode and rev.designated_acceptor == rev.author:
                raise ForbiddenError("The author cannot be the designated acceptor")
            if rev.approved_paths and not self.repo.execute(
                "SELECT 1 FROM path_grants WHERE revision_id=? AND digest=? AND (actor<>? OR ?)",
                (revision_id, rev.content_digest, rev.author, solo_mode),
            ):
                raise ForbiddenError("Separate protected path approval required")
            if supersedes_revision_id and supersedes_revision_id != rev.supersedes_revision_id:
                raise ValidationError("Freeze the replacement relationship first")
            for dep in rev.dependencies:
                up = self.repo.get_revision(dep.upstream_revision_id)
                parent = self.repo.get_run_by_revision(dep.upstream_revision_id)
                if (
                    not parent
                    or parent.state == RunState.CLOSED
                    or not up
                    or up.status != RevisionStatus.APPROVED
                    or up.contract_digest != dep.contract_digest
                ):
                    raise ValidationError("Upstream revision is stale")
            effective_supersede = supersedes_revision_id or rev.supersedes_revision_id
            if plan.active_revision_id and not effective_supersede:
                current = self.repo.get_run_by_revision(plan.active_revision_id)
                if current and current.state not in TERMINAL_STATES:
                    raise GateBlockedError("Freeze an explicit superseding revision")
            inherited_usage = BudgetUsage()
            affected_downstream: list[str] = []

            if effective_supersede:
                old_rev = self.repo.get_revision(effective_supersede)
                if old_rev is None:
                    raise NotFoundError(f"Superseded revision {effective_supersede!r} not found")
                if (
                    old_rev.plan_id != rev.plan_id
                    or old_rev.project_id != rev.project_id
                    or old_rev.seq >= rev.seq
                    or old_rev.status != RevisionStatus.APPROVED
                ):
                    raise ValidationError("Invalid replacement")
                previous = self.repo.get_run_by_revision(effective_supersede)
                if previous and (
                    previous.remote_pending
                    or previous.state in TERMINAL_STATES
                    or self.repo.execute(
                        "SELECT 1 FROM outstanding_usage WHERE run_id=?", (previous.run_id,)
                    )
                ):
                    raise GateBlockedError("Prior revision terminal or awaiting remote verdict")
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
                                        "cancel_requested": True,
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
                binding_digest=sha256_canonical(
                    [rev.content_digest, actor.actor_id, solo_mode, effective_supersede]
                ),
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

            experiment = self.repo.get_experiment(rev.plan_id)
            if experiment:
                if rev.seq != 1 or experiment.state != ExperimentState.PROPOSED:
                    raise GateBlockedError("Invalid proposal")
                self.repo.save_experiment(
                    experiment.model_copy(
                        update={"state": ExperimentState.APPROVED, "updated_at": now}
                    )
                )
            policies = self.repo.list_experiments(project.project_id)
            policy = next(
                (
                    x.candidate_policy
                    for x in policies
                    if x.state in (ExperimentState.L2_OBSERVING, ExperimentState.COMPLETED)
                ),
                rev.policy_version,
            )
            # The approved maximum is always a ceiling, even during an experiment.
            runtime_limits = rev.budget_limits.model_copy(deep=True)
            if (
                any(
                    x.state in (ExperimentState.APPROVED, ExperimentState.ROLLED_BACK)
                    for x in policies
                )
                and policy == "policy-v1"
            ):
                runtime_limits.max_concurrent_slots = 1
            run = Run(
                run_id=_new_id("run"),
                project_id=project.project_id,
                plan_id=rev.plan_id,
                revision_id=revision_id,
                revision_digest=rev.content_digest,
                state=RunState.CLOSED if experiment else RunState.QUEUED,
                substate="experiment_approved" if experiment else "",
                target_branch=rev.target_branch,
                approved_baseline_sha=snapshot.base_sha,
                target_baseline_sha=snapshot.base_sha,
                is_production_branch=is_prod,
                solo_mode=solo_mode,
                lease_epoch=1,
                budget_limits=runtime_limits,
                budget_usage=inherited_usage,
                policy_version=policy,
                created_at=now,
                updated_at=now,
            )
            self.repo.save_run(run)
            self.repo.save_plan(
                plan.model_copy(update={"active_revision_id": revision_id, "updated_at": now}),
                expected_etag=plan.etag,
            )
            self._emit(
                event_type="ExperimentApproved" if experiment else "RevisionApproved",
                project_id=project.project_id,
                aggregate_id=run.run_id,
                actor=actor.actor_id,
                cause=approval.approval_id,
                data={
                    "revision_id": revision_id,
                    "policy": run.policy_version,
                    "provider": self.agent.adapter_name,
                    "risk": "protected" if rev.approved_paths else "normal",
                    "solo_mode": solo_mode,
                    "supersedes": effective_supersede,
                    "affected_downstream": affected_downstream,
                    "target_baseline_sha": snapshot.base_sha,
                },
            )
            return approval, run, affected_downstream
