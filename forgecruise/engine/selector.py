"""Work discovery, scheduling eligibility, conflict checks, PR approval polling, and claim."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Any

from forgecruise.config import (
    HandoffMode,
    PathOverlapPolicy,
    WorkerRole,
)
from forgecruise.engine.reconciler import _ReconcilerMixin
from forgecruise.engine.types import (
    DEFAULT_CLAIM_STALE_AFTER_SEC,
    _matches_owner,
    _normalize_worker_role,
    _PendingWorkItem,
)
from forgecruise.handoff import _is_envelope_expired
from forgecruise.models import (
    DispatchMode,
    HandoffEnvelope,
    HandoffState,
    Lesson,
    NeedsHumanGate,
    PullRequestState,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecStatus,
)
from forgecruise.workspace import paths_may_overlap


class _SelectorMixin(_ReconcilerMixin):
    """Side-effect-free work discovery, exclusivity checks, approval polling, and claiming."""

    def inspect_pending_work(
        self,
        *,
        spec_id: str | None = None,
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
    ) -> list[dict[str, Any]]:
        """Side-effect-free eligibility check mirroring `tick()`'s exact routing rules."""
        effective_role = _normalize_worker_role(worker_role, self.config.worker_role)
        effective_owner = (
            owner_filter.strip() or None if owner_filter is not None else self.config.owner_filter
        )
        normalized_spec_id = spec_id.strip().upper() if spec_id and spec_id.strip() else None

        specs = self.spec_store.list_specs(include_archived=True)
        envelopes = self._read_handoff_envelopes(pull_first=False)
        pending = self._collect_pending_work(
            specs=specs,
            envelopes_by_id=envelopes,
            effective_role=effective_role,
            effective_owner=effective_owner,
            normalized_spec_id=normalized_spec_id,
        )
        return [
            {
                "spec_id": item.spec.id,
                "title": item.spec.title,
                "kind": item.spec.kind.value,
                "action": item.action,
                "stage": item.stage,
                "target_branch": item.spec.target_branch,
                "owner": item.spec.owner,
                "dispatch_mode": item.spec.dispatch_mode.value,
                "pr_number": (
                    item.pr.number
                    if item.pr is not None
                    else (
                        item.handoff.pr_number
                        if item.handoff is not None
                        else (item.latest_run.pr_number if item.latest_run is not None else None)
                    )
                ),
                "head_sha": item.head_sha,
                "reason": item.reason,
            }
            for item in pending
        ]

    @staticmethod
    def sort_dispatch_candidates(specs: Sequence[SpecContract]) -> list[SpecContract]:
        """Return candidate Specs ordered deterministically by Spec ID."""
        return sorted(specs, key=lambda item: item.id)

    @staticmethod
    def has_branch_promotion_conflict(
        candidate: SpecContract,
        running_specs: Sequence[SpecContract],
    ) -> bool:
        """Enforce bidirectional mutual exclusion on Promotion source branches."""
        for active in running_specs:
            if active.id == candidate.id:
                continue
            if (
                candidate.is_promotion
                and candidate.promote_from
                and (
                    active.target_branch == candidate.promote_from
                    or active.promote_from == candidate.promote_from
                )
            ):
                return True
            if (
                active.is_promotion
                and active.promote_from
                and (
                    candidate.target_branch == active.promote_from
                    or candidate.promote_from == active.promote_from
                )
            ):
                return True
        return False

    def find_path_overlap_conflict(
        self,
        candidate: SpecContract,
        running_specs: Sequence[SpecContract],
    ) -> str | None:
        """Return the conflicting active Spec ID when `path_overlap_policy=defer` triggers."""
        if self.config.path_overlap_policy != PathOverlapPolicy.DEFER:
            return None
        if candidate.is_promotion:
            return None
        for active in running_specs:
            if active.id == candidate.id or active.is_promotion:
                continue
            if active.target_branch != candidate.target_branch:
                continue
            if paths_may_overlap(candidate.allowed_paths, active.allowed_paths):
                return active.id
        return None

    def _list_active_runs(self) -> list[RunRecord]:
        return [
            run
            for run in self.store.list_runs(
                phases=[phase for phase in RunPhase if phase.is_transient]
            )
            if not (run.stage == RunStage.DISPATCH and run.finished_at is not None)
        ]

    def _transition_spec_review_gates(
        self,
        *,
        specs: list[SpecContract],
        effective_role: WorkerRole,
        effective_owner: str | None,
        normalized_spec_id: str | None,
    ) -> list[SpecContract]:
        transitioned = False
        for spec in specs:
            if normalized_spec_id and spec.id != normalized_spec_id:
                continue
            if not _matches_owner(spec, effective_owner):
                continue
            if spec.archived or spec.status != SpecStatus.READY:
                continue
            if spec.is_promotion and effective_role == WorkerRole.DISPATCH:
                continue
            if not spec.is_promotion and not self._matches_dispatch_mode(spec, effective_role):
                continue
            latest = self.store.get_latest_run_for_spec(spec.id)
            if latest is not None and (
                latest.phase.is_transient or latest.phase == RunPhase.NEEDS_HUMAN
            ):
                continue
            if spec.spec_review and not spec.spec_approved:
                self.spec_store.set_status(spec.id, SpecStatus.REVIEW_REQUIRED)
                self.store.append_event(
                    "spec.review_required",
                    f"Spec {spec.id} requires human spec approval before execution.",
                    spec_id=spec.id,
                )
                transitioned = True
        if transitioned:
            return self.sync_specs()
        return specs

    def poll_approved_prs(
        self,
        *,
        spec_id: str | None = None,
        exclude_spec_ids: Collection[str] | None = None,
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
    ) -> list[RunRecord]:
        """Check awaiting-approval PRs outside `exclude_spec_ids` and land ready/merged ones."""
        effective_role = _normalize_worker_role(worker_role, self.config.worker_role)
        if effective_role not in {WorkerRole.ALL, WorkerRole.CONVERGE}:
            return []

        effective_owner = (
            owner_filter.strip() or None if owner_filter is not None else self.config.owner_filter
        )
        normalized_spec_id = spec_id.strip().upper() if spec_id and spec_id.strip() else None
        excluded = {item.strip().upper() for item in (exclude_spec_ids or ()) if item.strip()}

        specs = self.sync_specs()
        processed: list[RunRecord] = []

        for spec in specs:
            if normalized_spec_id and spec.id != normalized_spec_id:
                continue
            if spec.id in excluded:
                continue
            if not _matches_owner(spec, effective_owner):
                continue
            if spec.archived or spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED}:
                continue

            latest = self.store.get_latest_run_for_spec(spec.id)
            if latest is None or latest.phase != RunPhase.NEEDS_HUMAN:
                continue

            if latest.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL:
                pr = self.host.get_pull_request(
                    branch_name=latest.branch_name,
                    pr_number=latest.pr_number,
                )
                if pr is None:
                    continue
                if pr.state == PullRequestState.MERGED:
                    processed.append(self._record_external_merge(spec, latest, pr))
                elif (
                    not spec.is_promotion
                    and pr.state == PullRequestState.OPEN
                    and latest.head_sha
                    and (live_sha := self._resolve_live_pr_head_sha(latest.branch_name, pr))
                    and live_sha != latest.head_sha
                ):
                    # New commits pushed to the PR branch; defer to converge re-evaluation
                    continue
                elif self._is_pr_ready_to_merge(spec.target_branch, pr):
                    processed.append(self._complete_merge(spec, latest, pr))
                continue

            if not spec.is_promotion and latest.pr_number is not None:
                pr = self.host.get_pull_request(
                    branch_name=latest.branch_name,
                    pr_number=latest.pr_number,
                )
                if pr is not None and pr.state == PullRequestState.MERGED:
                    processed.append(self._record_external_merge(spec, latest, pr))

        return processed

    def select_dispatchable_specs(
        self,
        *,
        max_slots: int,
        spec_id: str | None = None,
        in_flight_specs: Sequence[SpecContract] | None = None,
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
    ) -> tuple[list[SpecContract], list[tuple[str, str]]]:
        """Select up to `max_slots` eligible Specs honoring role, promotion, and path rules."""
        if max_slots <= 0:
            return [], []

        effective_role = _normalize_worker_role(worker_role, self.config.worker_role)
        effective_owner = (
            owner_filter.strip() or None if owner_filter is not None else self.config.owner_filter
        )
        normalized_spec_id = spec_id.strip().upper() if spec_id and spec_id.strip() else None

        specs = self.sync_specs()
        specs = self._transition_spec_review_gates(
            specs=specs,
            effective_role=effective_role,
            effective_owner=effective_owner,
            normalized_spec_id=normalized_spec_id,
        )
        specs_by_id = {item.id: item for item in specs}
        envelopes = self._read_handoff_envelopes(pull_first=False)
        pending = self._collect_pending_work(
            specs=specs,
            envelopes_by_id=envelopes,
            effective_role=effective_role,
            effective_owner=effective_owner,
            normalized_spec_id=normalized_spec_id,
        )

        merge_actions = {"record_external_merge", "complete_merge"}
        executable_specs = [item.spec for item in pending if item.action not in merge_actions]

        running_by_id: dict[str, SpecContract] = {}
        for active_spec in in_flight_specs or ():
            running_by_id[active_spec.id] = active_spec
        for active_run in self._list_active_runs():
            if active_run.spec_id not in running_by_id:
                spec_obj = specs_by_id.get(active_run.spec_id)
                if spec_obj is not None:
                    running_by_id[spec_obj.id] = spec_obj
        running_specs = list(running_by_id.values())

        selected: list[SpecContract] = []
        deferred_reasons: list[tuple[str, str]] = []

        for candidate in self.sort_dispatch_candidates(executable_specs):
            if len(selected) >= max_slots:
                break
            if candidate.id in running_by_id:
                continue

            active_pool = [*running_specs, *selected]
            if self.has_branch_promotion_conflict(candidate, active_pool):
                branch_label = candidate.promote_from or candidate.target_branch
                deferred_reasons.append(
                    (
                        candidate.id,
                        f"Deferred due to Promotion branch exclusivity on {branch_label!r}.",
                    )
                )
                continue

            if normalized_spec_id is None:
                overlap_id = self.find_path_overlap_conflict(candidate, active_pool)
                if overlap_id is not None:
                    deferred_reasons.append(
                        (
                            candidate.id,
                            f"Deferred due to allowed_paths overlap with active Spec "
                            f"{overlap_id} on {candidate.target_branch!r}.",
                        )
                    )
                    continue

            selected.append(candidate)

        return selected, deferred_reasons

    def _resolve_claim_stage(
        self,
        spec: SpecContract,
        *,
        effective_role: WorkerRole,
        envelopes_by_id: dict[str, HandoffEnvelope] | None = None,
    ) -> RunStage:
        if spec.is_promotion:
            return RunStage.CONVERGE
        if effective_role == WorkerRole.DISPATCH:
            return RunStage.DISPATCH
        if effective_role == WorkerRole.CONVERGE:
            return RunStage.CONVERGE

        # WorkerRole.ALL: distinguish Converge pickup (handoff / manual push / completed dispatch)
        envelopes = (
            envelopes_by_id
            if envelopes_by_id is not None
            else self._read_handoff_envelopes(pull_first=False)
        )
        envelope = envelopes.get(spec.id.upper())
        latest = self.store.get_latest_run_for_spec(spec.id)

        if (
            latest is not None
            and latest.phase == RunPhase.NEEDS_HUMAN
            and latest.pr_number is not None
            and latest.head_sha
        ):
            pr = self.host.get_pull_request(
                branch_name=latest.branch_name,
                pr_number=latest.pr_number,
            )
            if (
                pr is not None
                and pr.state == PullRequestState.OPEN
                and (live_sha := self._resolve_live_pr_head_sha(latest.branch_name, pr))
                and live_sha != latest.head_sha
            ):
                return RunStage.CONVERGE

        if envelope is not None and envelope.state == HandoffState.READY_FOR_CONVERGE:
            return RunStage.CONVERGE

        if (
            not self._handoff_enabled()
            and latest is not None
            and latest.stage == RunStage.DISPATCH
            and latest.finished_at is not None
            and latest.phase.is_transient
        ):
            return RunStage.CONVERGE

        return RunStage.FULL

    def _can_resume_existing_run_for_claim(
        self,
        spec: SpecContract,
        *,
        stage: RunStage,
        latest: RunRecord,
    ) -> bool:
        if (
            latest.stage == RunStage.DISPATCH
            and latest.finished_at is not None
            and latest.phase.is_transient
        ):
            if stage == RunStage.CONVERGE:
                return True
            if stage in {RunStage.DISPATCH, RunStage.FULL} and self._handoff_enabled():
                envelopes = self._read_handoff_envelopes(pull_first=False)
                return spec.id.upper() not in envelopes

        if (
            stage == RunStage.CONVERGE
            and not spec.is_promotion
            and latest.phase == RunPhase.NEEDS_HUMAN
        ):
            if latest.pr_number is not None and latest.head_sha:
                pr = self.host.get_pull_request(
                    branch_name=latest.branch_name,
                    pr_number=latest.pr_number,
                )
                if (
                    pr is not None
                    and pr.state == PullRequestState.OPEN
                    and (live_sha := self._resolve_live_pr_head_sha(latest.branch_name, pr))
                    and live_sha != latest.head_sha
                ):
                    return True
            envelopes = self._read_handoff_envelopes(pull_first=False)
            envelope = envelopes.get(spec.id.upper())
            if envelope is not None and envelope.state == HandoffState.READY_FOR_CONVERGE:
                already_paused_same_head = (
                    latest.head_sha is not None
                    and envelope.head_sha is not None
                    and latest.head_sha == envelope.head_sha
                )
                if not already_paused_same_head:
                    return True

        return False

    def claim_spec_run(
        self,
        spec: SpecContract,
        *,
        stage: RunStage = RunStage.FULL,
    ) -> tuple[RunRecord, list[Lesson]] | None:
        """Atomically claim `spec`, allocate a `RunRecord`, sync specs, and emit `run.started`."""
        executor_host = self.config.resolved_host_id()
        if spec.is_promotion:
            if not spec.promote_from:
                raise ValueError(f"Spec {spec.id} is not a Promotion Spec (promote_from is unset)")
            effective_stage = RunStage.CONVERGE
            phase = RunPhase.VERIFYING
            branch_name = spec.promote_from
            max_autofix_rounds = (
                self.config.max_autofix_rounds if self.config.promotion_autofix else 0
            )
            active_lessons: list[Lesson] = []
            lesson_ids: list[str] = []
        else:
            effective_stage = stage
            branch_name = f"fc/{spec.id}-{spec.slug}"
            active_lessons = self._lesson_provider(spec)
            lesson_ids = [lesson.id for lesson in active_lessons]
            if effective_stage == RunStage.DISPATCH:
                phase = RunPhase.CODING
                max_autofix_rounds = self.config.max_dispatch_autofix_rounds
            elif effective_stage == RunStage.CONVERGE:
                phase = RunPhase.IN_REVIEW
                max_autofix_rounds = self.config.max_autofix_rounds
            else:
                phase = RunPhase.CODING
                max_autofix_rounds = self.config.max_autofix_rounds

        with self._claim_lock:
            run = self.store.claim_and_create_run(
                spec_id=spec.id,
                phase=phase,
                branch_name=branch_name,
                target_branch=spec.target_branch,
                max_autofix_rounds=max_autofix_rounds,
                lessons_used=lesson_ids,
                stage=effective_stage,
                executor_host=executor_host,
            )
            if run is None:
                latest = self.store.get_latest_run_for_spec(spec.id)
                if latest is None or not self._can_resume_existing_run_for_claim(
                    spec,
                    stage=effective_stage,
                    latest=latest,
                ):
                    return None
                run = RunRecord(
                    id=self.store.next_run_id(),
                    spec_id=spec.id,
                    phase=phase,
                    stage=effective_stage,
                    branch_name=branch_name,
                    target_branch=spec.target_branch,
                    max_autofix_rounds=max_autofix_rounds,
                    executor_host=executor_host,
                    lessons_used=lesson_ids,
                )
                self.store.create_run(run)

        self.sync_specs()
        if spec.is_promotion:
            self.store.append_event(
                "run.started",
                (
                    f"Started promotion run {run.id} for {spec.id} "
                    f"({branch_name} -> {spec.target_branch})."
                ),
                spec_id=spec.id,
                run_id=run.id,
                payload={
                    "branch": branch_name,
                    "target_branch": spec.target_branch,
                    "promotion": True,
                },
            )
        else:
            self.store.append_event(
                "run.started",
                f"Started autonomous run {run.id} for {spec.id}.",
                spec_id=spec.id,
                run_id=run.id,
                payload={
                    "stage": effective_stage.value,
                    "branch": branch_name,
                    "lessons": lesson_ids,
                    "executor_host": executor_host,
                },
            )
        return run, active_lessons

    def _matches_dispatch_mode(self, spec: SpecContract, effective_role: WorkerRole) -> bool:
        if effective_role == WorkerRole.CONVERGE:
            return False
        if effective_role == WorkerRole.DISPATCH:
            return spec.dispatch_mode in {DispatchMode.LOCAL, DispatchMode.ANY}
        if self.config.handoff_mode == HandoffMode.GIT_STATE:
            return spec.dispatch_mode in {DispatchMode.SHARED, DispatchMode.ANY}
        return True

    def _collect_pending_work(
        self,
        *,
        specs: list[SpecContract],
        envelopes_by_id: dict[str, HandoffEnvelope],
        effective_role: WorkerRole,
        effective_owner: str | None,
        normalized_spec_id: str | None,
    ) -> list[_PendingWorkItem]:
        by_id = {spec.id: spec for spec in specs}
        items: list[_PendingWorkItem] = []
        queued_ids: set[str] = set()

        # Phase 1: Converge-owned items (approvals, manual-push resumes, ready_for_converge)
        if effective_role in {WorkerRole.ALL, WorkerRole.CONVERGE}:
            for spec in specs:
                if normalized_spec_id and spec.id != normalized_spec_id:
                    continue
                if not _matches_owner(spec, effective_owner):
                    continue
                if spec.archived or spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED}:
                    continue

                latest = self.store.get_latest_run_for_spec(spec.id)
                envelope = envelopes_by_id.get(spec.id.upper())

                # 1a. Awaiting PR approval (both regular and Promotion Specs)
                if (
                    latest is not None
                    and latest.phase == RunPhase.NEEDS_HUMAN
                    and latest.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
                ):
                    pr = self.host.get_pull_request(
                        branch_name=latest.branch_name,
                        pr_number=latest.pr_number,
                    )
                    if pr is None:
                        continue
                    if pr.state == PullRequestState.MERGED:
                        items.append(
                            _PendingWorkItem(
                                spec=spec,
                                action="record_external_merge",
                                stage="converge",
                                reason=f"PR #{pr.number} was merged externally.",
                                latest_run=latest,
                                pr=pr,
                                handoff=envelope,
                                head_sha=pr.head_sha,
                            )
                        )
                        queued_ids.add(spec.id)
                    elif (
                        not spec.is_promotion
                        and pr.state == PullRequestState.OPEN
                        and latest.head_sha
                        and (live_sha := self._resolve_live_pr_head_sha(latest.branch_name, pr))
                        and live_sha != latest.head_sha
                    ):
                        items.append(
                            _PendingWorkItem(
                                spec=spec,
                                action="converge",
                                stage="converge",
                                reason=(
                                    f"PR #{pr.number} head_sha advanced "
                                    f"({latest.head_sha[:8]} -> {live_sha[:8]})."
                                ),
                                latest_run=latest,
                                pr=pr,
                                handoff=envelope,
                                head_sha=live_sha,
                            )
                        )
                        queued_ids.add(spec.id)
                    elif self._is_pr_ready_to_merge(spec.target_branch, pr):
                        items.append(
                            _PendingWorkItem(
                                spec=spec,
                                action="complete_merge",
                                stage="converge",
                                reason=f"PR #{pr.number} is approved and checks are green.",
                                latest_run=latest,
                                pr=pr,
                                handoff=envelope,
                                head_sha=pr.head_sha,
                            )
                        )
                        queued_ids.add(spec.id)
                    continue

                if spec.is_promotion:
                    continue

                # 1b. Paused Converge/Full run with open PR whose head_sha advanced after push
                if (
                    latest is not None
                    and latest.phase == RunPhase.NEEDS_HUMAN
                    and latest.pr_number is not None
                ):
                    pr = self.host.get_pull_request(
                        branch_name=latest.branch_name,
                        pr_number=latest.pr_number,
                    )
                    if pr is None:
                        continue
                    if pr.state == PullRequestState.MERGED:
                        items.append(
                            _PendingWorkItem(
                                spec=spec,
                                action="record_external_merge",
                                stage="converge",
                                reason=f"PR #{pr.number} was merged externally.",
                                latest_run=latest,
                                pr=pr,
                                handoff=envelope,
                                head_sha=pr.head_sha,
                            )
                        )
                        queued_ids.add(spec.id)
                        continue
                    if pr.state == PullRequestState.OPEN and latest.head_sha:
                        live_sha = self._resolve_live_pr_head_sha(latest.branch_name, pr)
                        if live_sha and live_sha != latest.head_sha:
                            items.append(
                                _PendingWorkItem(
                                    spec=spec,
                                    action="converge",
                                    stage="converge",
                                    reason=(
                                        f"Detected manual push on PR #{pr.number} "
                                        f"({latest.head_sha[:8]} -> {live_sha[:8]})."
                                    ),
                                    latest_run=latest,
                                    pr=pr,
                                    handoff=envelope,
                                    head_sha=live_sha,
                                )
                            )
                            queued_ids.add(spec.id)
                    continue

                # 1c. Handoff envelope marked ready_for_converge on fc/state
                if envelope is not None and envelope.state == HandoffState.READY_FOR_CONVERGE:
                    in_flight = (
                        latest is not None
                        and latest.phase.is_transient
                        and not (
                            latest.stage == RunStage.DISPATCH and latest.finished_at is not None
                        )
                    )
                    already_paused_same_head = (
                        latest is not None
                        and latest.phase == RunPhase.NEEDS_HUMAN
                        and latest.head_sha is not None
                        and envelope.head_sha is not None
                        and latest.head_sha == envelope.head_sha
                    )
                    if not in_flight and not already_paused_same_head:
                        items.append(
                            _PendingWorkItem(
                                spec=spec,
                                action="converge",
                                stage="converge",
                                reason=(
                                    f"Handoff ready_for_converge from {envelope.executor_host}."
                                ),
                                latest_run=latest,
                                handoff=envelope,
                                head_sha=envelope.head_sha,
                            )
                        )
                        queued_ids.add(spec.id)
                    continue

                # 1d. Completed same-host Dispatch waiting for Converge (non-git_state mode)
                if (
                    not self._handoff_enabled()
                    and latest is not None
                    and latest.stage == RunStage.DISPATCH
                    and latest.finished_at is not None
                    and latest.phase.is_transient
                ):
                    items.append(
                        _PendingWorkItem(
                            spec=spec,
                            action="converge",
                            stage="converge",
                            reason="Completed same-host dispatch waiting for converge.",
                            latest_run=latest,
                            handoff=envelope,
                            head_sha=latest.head_sha,
                        )
                    )
                    queued_ids.add(spec.id)
                    continue

                # 1e. Dedicated converge host picking up an open fc/<ID>-<slug> PR without fc/state
                if (
                    effective_role == WorkerRole.CONVERGE
                    and latest is None
                    and envelope is None
                    and spec.status == SpecStatus.READY
                    and not (spec.spec_review and not spec.spec_approved)
                ):
                    branch_name = f"fc/{spec.id}-{spec.slug}"
                    pr = self.host.get_pull_request(branch_name=branch_name)
                    if pr is not None and pr.state == PullRequestState.OPEN:
                        deps_merged = all(
                            dep_id in by_id and by_id[dep_id].status == SpecStatus.MERGED
                            for dep_id in spec.depends_on
                        )
                        if deps_merged:
                            items.append(
                                _PendingWorkItem(
                                    spec=spec,
                                    action="converge",
                                    stage="converge",
                                    reason=f"Open PR #{pr.number} awaiting converge.",
                                    pr=pr,
                                    head_sha=pr.head_sha,
                                )
                            )
                            queued_ids.add(spec.id)

        # Phase 2: Ready Specs eligible for Promotion, Dispatch, or Solo Full Execution
        for spec in specs:
            if spec.id in queued_ids:
                continue
            if normalized_spec_id and spec.id != normalized_spec_id:
                continue
            if not _matches_owner(spec, effective_owner):
                continue
            if spec.archived or spec.status != SpecStatus.READY:
                continue

            envelope = envelopes_by_id.get(spec.id.upper())
            latest = self.store.get_latest_run_for_spec(spec.id)
            completed_dispatch_cleared_on_state = (
                self._handoff_enabled()
                and envelope is None
                and latest is not None
                and latest.stage == RunStage.DISPATCH
                and latest.finished_at is not None
            )
            if (
                latest is not None
                and not completed_dispatch_cleared_on_state
                and (latest.phase.is_transient or latest.phase == RunPhase.NEEDS_HUMAN)
            ):
                continue

            if spec.spec_review and not spec.spec_approved:
                continue

            deps_merged = all(
                dep_id in by_id and by_id[dep_id].status == SpecStatus.MERGED
                for dep_id in spec.depends_on
            )
            if not deps_merged:
                continue

            if spec.is_promotion:
                if effective_role not in {WorkerRole.ALL, WorkerRole.CONVERGE}:
                    continue
                if not self._is_promotion_drained(spec, specs):
                    continue
                items.append(
                    _PendingWorkItem(
                        spec=spec,
                        action="promotion",
                        stage="converge",
                        reason=(
                            f"Promotion branch {spec.promote_from!r} drained and ready for "
                            f"promotion into {spec.target_branch!r}."
                        ),
                    )
                )
                queued_ids.add(spec.id)
                continue

            if not self._matches_dispatch_mode(spec, effective_role):
                continue

            if envelope is not None:
                if envelope.state in {
                    HandoffState.NEEDS_HUMAN,
                    HandoffState.READY_FOR_CONVERGE,
                    HandoffState.MERGED,
                }:
                    continue
                if envelope.state in {
                    HandoffState.CLAIMING,
                    HandoffState.RUNNING,
                    HandoffState.CONVERGING,
                } and not _is_envelope_expired(
                    envelope, stale_after_sec=DEFAULT_CLAIM_STALE_AFTER_SEC
                ):
                    continue

            action = "dispatch" if effective_role == WorkerRole.DISPATCH else "execute"
            reason = (
                f"Ready for local dispatch ({spec.dispatch_mode.value})."
                if action == "dispatch"
                else f"Ready for full autonomous execution ({spec.dispatch_mode.value})."
            )
            items.append(
                _PendingWorkItem(
                    spec=spec,
                    action=action,
                    stage="dispatch",
                    reason=reason,
                )
            )
            queued_ids.add(spec.id)

        return items
