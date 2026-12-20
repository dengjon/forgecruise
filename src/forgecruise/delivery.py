"""ForgeCruise delivery operations."""

from __future__ import annotations

import threading
from typing import Any

from forgecruise.canonical import sha256_canonical
from forgecruise.errors import (
    EvidenceInvalidError,
    InfraError,
    PatchConflictError,
)
from forgecruise.models import (
    Actor,
    ActorRole,
    Candidate,
    DecisionAction,
    EvidenceBundle,
    EvidenceItem,
    EvidenceQuad,
    ExceptionRootCause,
    ExceptionState,
    Run,
    RunState,
)
from forgecruise.scheduler import latest_outputs
from forgecruise.state import TERMINAL_STATES, _new_id


class Delivery:
    def _repair_conflict(self, run, actor, base):
        self._invalidate_run_artifacts(run, "patch_conflict")
        run, violation = self._record_and_guard_budget(
            run, attempt_id=_new_id("conflict"), seq=1, actor=actor, repair_rounds_delta=1
        )
        if violation:
            return run
        feedback = {
            "reason": "patch_conflict",
            "base": base,
            "instruction": "Rebuild on the new base and preserve upstream changes.",
        }
        return self._transition_run(
            run,
            RunState.REPAIR,
            actor=actor,
            substate="patch_conflict",
            bump_lease=True,
            updates={"target_baseline_sha": base, "feedback": [*run.feedback, feedback]},
            event_type="PatchConflict",
        )

    def _checking_phase(self, run_id: str, *, actor_id: str) -> Run:
        run = self.repo.get_run(run_id)
        assert run is not None
        project = self.repo.get_project(run.project_id)
        rev = self.repo.get_revision(run.revision_id)
        graph = self.repo.get_task_graph(run.run_id)
        assert project is not None and rev is not None and graph is not None

        history = self.repo.list_attempts(run.run_id)
        attempts = latest_outputs(self.repo, graph)
        dev_sessions = {a.session_id for a in history}
        dev_actors = {a.agent_adapter for a in history}
        dev_actors.add(rev.author)

        snapshot = self.vcs.read_snapshot(project, run.target_branch)
        base_sha = snapshot.base_sha
        try:
            combined_patch, head_sha, local_merge_tree_sha = self.agent.materialize(
                run, rev, attempts, self.object_store, base_sha
            )
        except PatchConflictError:
            with self.repo.transaction():
                current = self.repo.get_run(run_id)
                if current.version != run.version or current.lease_epoch != run.lease_epoch:
                    return current
                return self._repair_conflict(current, actor_id, base_sha)
        if not combined_patch or not head_sha or not local_merge_tree_sha:
            raise EvidenceInvalidError("Missing candidate input")
        patch_digest = self.object_store.put(combined_patch, "text/x-diff")
        candidate = Candidate(
            candidate_id=_new_id("cand"),
            run_id=run.run_id,
            revision_id=rev.revision_id,
            head_sha=head_sha,
            base_sha=base_sha,
            local_merge_tree_sha=local_merge_tree_sha,
            patch_digest=patch_digest,
            branch_name=f"forgecruise/{run.plan_id}/{run.run_id}",
            created_at=self.clock.now(),
        )

        # M4 deterministic verification + fresh read-only independent review
        check_epoch = run.lease_epoch
        run, ver_res = self._meter_phase(
            run,
            "verify",
            actor_id,
            lambda current: self.verifier.verify(current, rev, candidate, combined_patch),
        )
        if ver_res is None:
            return run
        run, rev_res = self._meter_phase(
            run,
            "review",
            actor_id,
            lambda current: self.verifier.review(
                current, rev, candidate, combined_patch, dev_sessions, dev_actors
            ),
        )
        if rev_res is None:
            return run

        with self.repo.transaction():
            run = self.repo.get_run(run_id)
            assert run is not None
            if (
                run.state != RunState.CHECKING
                or run.lease_epoch != check_epoch
                or run.remote_pending
            ):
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
            if not (
                ver_res.passed
                and rev_res.passed
                and not rev_res.blocking_findings
                and ver_res.test_log
                and rev_res.review_log
                and set(rev.verify_commands) <= ver_res.command_exit_codes.keys()
                and not any(ver_res.command_exit_codes.values())
            ):
                run = run.model_copy(
                    update={
                        "feedback": [
                            *run.feedback,
                            {
                                "reason": ver_res.summary,
                                "findings": rev_res.blocking_findings,
                                "log": self.object_store.put(ver_res.test_log, "text/plain"),
                            },
                        ]
                    }
                )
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
                    sig = self.issuer.sign_item(
                        candidate.candidate_id, clause.clause_id, kind, obj_digest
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
                runtime_fingerprint={
                    **ver_res.runtime_fingerprint,
                    "issuer": self.issuer.public.hex(),
                    "provider": self.agent.adapter_name,
                    "repository": project.project_id,
                    "target": run.target_branch,
                    "baseline": run.approved_baseline_sha,
                    "approval": self.repo.list_approvals(run.revision_id)[0].binding_digest,
                    "commands": sha256_canonical(ver_res.command_exit_codes),
                    "patch": candidate.patch_digest,
                    "outputs": sha256_canonical(
                        [
                            [a.node_id, a.attempt_id, a.patch_digest, a.agent_adapter]
                            for a in attempts
                        ]
                    ),
                },
                policy_version=run.policy_version,
                reviewer_id=rev_res.reviewer_id,
                reviewer_session_id=rev_res.reviewer_session_id,
                review_passed=True,
                tests_passed=True,
                items=items,
                prior_returns=prior_returns,
                created_at=self.clock.now(),
            )
            bundle = self.issuer.seal(bundle)
            self.repo.save_candidate(candidate)
            self.repo.execute(
                "INSERT INTO publications VALUES(?,?,?)",
                (run_id, candidate.candidate_id, bundle.model_dump_json()),
            )
            run = run.model_copy(
                update={
                    "remote_pending": True,
                    "active_candidate_id": candidate.candidate_id,
                    "substate": "publishing",
                }
            )
            self.repo.save_run(run)
            self._emit(
                event_type="PublicationRequested",
                actor=actor_id,
                project_id=run.project_id,
                aggregate_id=run_id,
                cause=candidate.candidate_id,
            )
        return self._publish(run, actor_id, recover=False)

    def _publish(self, run, actor_id, *, recover):
        staged = self.repo.execute(
            "SELECT candidate_id,staged FROM publications WHERE run_id=?", (run.run_id,)
        )
        if not staged:
            return run
        candidate = self.repo.get_candidate(staged[0][0])
        project = self.repo.get_project(run.project_id)
        bundle = EvidenceBundle.model_validate_json(staged[0][1])
        from forgecruise.evidence import verify_signature

        verify_signature(bundle, self.issuer.public)
        key = f"pub:{run.run_id}:{candidate.candidate_id}"
        try:
            result = self.vcs.lookup_publication(project, candidate, key) if recover else None
            if result is None and not run.cancel_requested:
                result = self.vcs.publish_candidate(
                    idempotency_key=key,
                    project=project,
                    run=run,
                    candidate=candidate,
                    patch_bytes=self.object_store.get(candidate.patch_digest),
                )
        except (OSError, InfraError):
            with self.repo.transaction():
                current = self.repo.get_run(run.run_id)
                return self._block_run_with_exception(
                    current,
                    root_cause=ExceptionRootCause.REMOTE_UNKNOWN,
                    scope_key=key,
                    summary="Publication unknown",
                    details={"key": key},
                    recovery_condition="Reconcile publication",
                    actor=actor_id,
                )[0]
        with self.repo.transaction():
            run = self.repo.get_run(run.run_id)
            self.repo.execute("DELETE FROM publications WHERE run_id=?", (run.run_id,))
            run = run.model_copy(update={"remote_pending": False})
            self.repo.save_run(run)
            self._clear_remote(run, key)
            if run.cancel_requested:
                return self.cancel_run(
                    run.run_id,
                    reason="publication reconciled",
                    actor=Actor(actor_id=actor_id, role=ActorRole.SYSTEM),
                )
            if (
                run.state == RunState.BLOCKED
                and run.substate == ExceptionRootCause.REMOTE_UNKNOWN.value
            ):
                run = run.model_copy(update={"state": RunState.CHECKING})
                self.repo.save_run(run)
            if run.state != RunState.CHECKING:
                return run
            if (
                result.head_sha != candidate.head_sha
                or result.base_sha != candidate.base_sha
                or run.target_baseline_sha != candidate.base_sha
                or (
                    result.remote_merge_tree_sha
                    and result.remote_merge_tree_sha != candidate.local_merge_tree_sha
                )
            ):
                self._invalidate_run_artifacts(run, "publication drift")
                return self._block_run_with_exception(
                    run,
                    root_cause=ExceptionRootCause.MERGE_TREE_MISMATCH,
                    scope_key=key,
                    summary="Published inputs diverged",
                    details={},
                    recovery_condition="Verify candidate",
                    actor=actor_id,
                )[0]
            candidate = candidate.model_copy(
                update={
                    "pr_ref": result.change_id,
                    "branch_name": result.branch_name,
                    "remote_merge_tree_sha": result.remote_merge_tree_sha,
                }
            )
            self.repo.save_candidate(candidate)
            bundle = bundle.model_copy(
                update={"remote_merge_tree_sha": result.remote_merge_tree_sha}
            )
            bundle = self.issuer.seal(bundle)
            self.repo.save_bundle(bundle)
            self._emit(
                event_type="SummaryRequested",
                project_id=run.project_id,
                aggregate_id=run.run_id,
                actor=actor_id,
                cause=bundle.bundle_id,
            )

            ready = self._transition_run(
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

        # Best-effort M6 publishSummary (never mutates main state machine on failure)
        if candidate.pr_ref:
            try:
                sent = self.vcs.publish_summary(
                    project=project,
                    change_id=candidate.pr_ref,
                    summary_markdown=(
                        f"Bundle `{bundle.bundle_id}` ready (`{bundle.bundle_digest}`)"
                    ),
                )
            except Exception:
                sent = False
            if not sent:
                self._emit(
                    event_type="SummaryPublishWarning",
                    project_id=run.project_id,
                    aggregate_id=run.run_id,
                    actor=actor_id,
                    data={"bundle_id": bundle.bundle_id},
                )

        return ready

    def _clear_remote(self, run, key):
        for exc in self.repo.list_exceptions(run_id=run.run_id):
            if exc.scope_key == key and exc.state == ExceptionState.OPEN:
                self.repo.save_exception(
                    exc.model_copy(
                        update={
                            "state": ExceptionState.RESOLVED,
                            "resolved_by": "reconciler",
                            "resolved_at": self.clock.now(),
                        }
                    )
                )

    def poll_ready(self, run_id):
        """Hints and polls only invalidate evidence. They can never accept it."""
        with self.locks.setdefault(run_id, threading.RLock()):
            run = self.repo.get_run(run_id)
            if not run or run.state != RunState.READY:
                return
            bundle = self.repo.get_bundle(run.active_bundle_id)
            candidate = self.repo.get_candidate(run.active_candidate_id)
            project = self.repo.get_project(run.project_id)
            live = self.vcs.read_snapshot(project, run.target_branch, candidate.pr_ref)
            if live.base_sha != candidate.base_sha:
                self.notify_target_moved(
                    project_id=run.project_id,
                    target_branch=run.target_branch,
                    new_base_sha=live.base_sha,
                )
            elif (
                live.head_sha != candidate.head_sha
                or live.merged
                or not all(self.object_store.verify(item.object_digest) for item in bundle.items)
            ):
                with self.repo.transaction():
                    current = self.repo.get_run(run_id)
                    if current.version != run.version:
                        return
                    self._invalidate_run_artifacts(run, "candidate or object changed")
                    self._block_run_with_exception(
                        run,
                        root_cause=ExceptionRootCause.TAMPER_DETECTED,
                        scope_key="candidate:" + run_id,
                        summary="Candidate or object changed",
                        details={},
                        recovery_condition="Review evidence and approve replacement",
                        actor="poller",
                    )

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
