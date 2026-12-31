"""Branch provisioning, coding setup, and PR/handoff envelope builders."""

from __future__ import annotations

import threading
from pathlib import Path

from forgecruise.config import PrCreationMode
from forgecruise.engine._coding import CodingExecutor, SpecImmutabilityGuard
from forgecruise.engine._helpers import render_pr_body
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.engine._spec_drift import format_drift_context_for_coding, probe_spec_drift
from forgecruise.handoff import ClaimConflictError
from forgecruise.harness.lessons import select_lessons_within_budget
from forgecruise.models import (
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    Lesson,
    NeedsHumanGate,
    PullRequestInfo,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecStatus,
    compute_spec_sha,
    utc_now_iso,
)
from forgecruise.pr_report import PrReportContext
from forgecruise.research.seed import ResearchSeedError, consume_verified_research_seed
from forgecruise.workspace import WorkspaceError


def resolve_effective_base(spec: SpecContract, all_specs: list[SpecContract]) -> str | None:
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


def resolve_branch_parent(spec: SpecContract, all_specs: list[SpecContract]) -> str | None:
    for other in all_specs:
        if (
            other.status != SpecStatus.CLOSED
            and other.target_branch == spec.target_branch
            and other.base_branch
        ):
            return other.base_branch
    for other in all_specs:
        if (
            other.is_promotion
            and other.promote_from == spec.target_branch
            and not other.archived
            and other.status not in {SpecStatus.MERGED, SpecStatus.CLOSED}
        ):
            return other.target_branch
    for other in all_specs:
        if (
            other.status != SpecStatus.CLOSED
            and other.is_promotion
            and other.promote_from == spec.target_branch
        ):
            return other.target_branch
    return None


def ensure_target_branch_and_deps(
    runtime: EngineRuntime, spec: SpecContract, run: RunRecord
) -> str | None:
    all_specs = runtime.spec_store.list_specs(include_archived=True)
    by_id = {item.id: item for item in all_specs}
    effective_base = resolve_effective_base(spec, all_specs)
    provisioned_sha: str | None = None

    with runtime.repo_locks.git_admin():
        if not runtime.sandbox.branch_exists(spec.target_branch):
            if (
                not runtime.config.is_protected_branch(spec.target_branch)
                and effective_base is not None
            ):
                try:
                    provisioned_sha = runtime.host.ensure_branch(
                        branch_name=spec.target_branch, base_branch=effective_base
                    )
                except Exception as exc:
                    return (
                        f"Failed to provision integration branch {spec.target_branch!r} "
                        f"from {effective_base!r}: {exc}"
                    )
            elif runtime.config.is_protected_branch(spec.target_branch):
                return (
                    f"Protected target branch {spec.target_branch!r} does not exist "
                    "and cannot be auto-provisioned."
                )
            else:
                return (
                    f"Target branch {spec.target_branch!r} does not exist and has no "
                    "base_branch or active Promotion Spec to provision from."
                )

    if provisioned_sha is not None and effective_base is not None:
        runtime.store.append_event(
            "branch.provisioned",
            (
                f"Provisioned integration branch {spec.target_branch!r} "
                f"from {effective_base!r} ({provisioned_sha[:8]})."
            ),
            spec_id=spec.id,
            run_id=run.id,
            payload={
                "branch": spec.target_branch,
                "base_branch": effective_base,
                "sha": provisioned_sha,
            },
        )

    parent = effective_base or resolve_branch_parent(spec, all_specs)
    if parent is not None and spec.target_branch != parent:
        for dep_id in spec.depends_on:
            dep = by_id.get(dep_id)
            if dep is not None and dep.status == SpecStatus.MERGED and dep.target_branch == parent:
                merged_runs = runtime.store.list_runs(spec_id=dep_id, phases=[RunPhase.MERGED])
                dep_sha = merged_runs[0].merge_sha if merged_runs else None
                if (
                    dep_sha
                    and dep_sha != "merged"
                    and not runtime.sandbox.is_ancestor(dep_sha, spec.target_branch)
                ):
                    return (
                        f"Integration branch {spec.target_branch!r} does not contain merged "
                        f"dependency {dep_id} ({dep_sha[:8]}) from {parent!r}; sync {parent!r} "
                        f"into {spec.target_branch!r} before retrying."
                    )
    return None


def prepare_coding_execution(
    runtime: EngineRuntime,
    coding_executor: CodingExecutor,
    *,
    spec: SpecContract,
    run_stage: RunStage,
    handoff_stage: HandoffStage,
    claimed_run: RunRecord | None,
    active_lessons: list[Lesson] | None,
    stop_event: threading.Event | None,
) -> tuple[RunRecord, list[Lesson], Path | None, str | None, SpecImmutabilityGuard | None]:
    branch_name = f"fc/{spec.id}-{spec.slug}"
    executor_host = runtime.config.resolved_host_id()
    if runtime.handoff_enabled():
        assert runtime.handoff_channel is not None
        claim_env = HandoffEnvelope(
            project_id=runtime.project_id,
            spec_id=spec.id,
            spec_sha=compute_spec_sha(spec),
            owner=spec.owner,
            executor_host=executor_host,
            stage=handoff_stage,
            state=HandoffState.RUNNING,
            branch_name=branch_name,
        )
        try:
            runtime.handoff_channel.claim_spec(
                claim_env,
                execution_id=claimed_run.id if claimed_run is not None else None,
            )
        except ClaimConflictError:
            if claimed_run is not None:
                runtime.store.update_run(
                    claimed_run.model_copy(
                        update={
                            "phase": RunPhase.ABORTED,
                            "status_reason": "Skipped execution due to concurrent fc/state claim.",
                            "finished_at": utc_now_iso(),
                        }
                    )
                )
            raise

    guard = SpecImmutabilityGuard(runtime.spec_store, spec)
    raw_lessons = (
        list(active_lessons) if active_lessons is not None else runtime.lesson_provider(spec)
    )
    lp = runtime.config.lesson_policy
    lessons = select_lessons_within_budget(
        raw_lessons,
        max_lessons=lp.max_injected_lessons,
        max_bytes=lp.max_injected_bytes,
    )
    planned_lesson_ids = [item.id for item in lessons]

    if claimed_run is not None:
        run = claimed_run
    else:
        runtime.sync_specs()
        run = RunRecord(
            id=runtime.store.next_run_id(),
            spec_id=spec.id,
            phase=RunPhase.CODING,
            stage=run_stage,
            branch_name=branch_name,
            target_branch=spec.target_branch,
            max_autofix_rounds=(
                runtime.config.max_dispatch_autofix_rounds
                if run_stage == RunStage.DISPATCH
                else runtime.config.max_autofix_rounds
            ),
            executor_host=executor_host,
            lessons_used=[],
        )
        runtime.store.create_run(run)
        runtime.store.append_event(
            "run.started",
            f"Started autonomous run {run.id} for {spec.id}.",
            spec_id=spec.id,
            run_id=run.id,
            payload={
                "stage": run_stage.value,
                "branch": branch_name,
                "planned_lessons": planned_lesson_ids,
                "executor_host": executor_host,
            },
        )

    prov_err = ensure_target_branch_and_deps(runtime, spec, run)
    if prov_err is not None:
        paused = runtime.pause_cb(spec, run, prov_err, handoff_stage=handoff_stage)
        return paused, lessons, None, None, None

    try:
        wt_path, base_sha = runtime.sandbox.prepare_worktree(
            spec.id, branch_name, spec.target_branch
        )
    except WorkspaceError as exc:
        paused = runtime.pause_cb(spec, run, str(exc), handoff_stage=handoff_stage)
        return paused, lessons, None, None, None

    meta = runtime.safe_get_worktree_metadata(wt_path)
    run = runtime.store.update_run(
        run.model_copy(
            update={
                "worktree_path": str(wt_path),
                "base_sha": base_sha,
                "ade_provider": meta.get("ade_provider") or run.ade_provider,
                "ade_workspace_ref": meta.get("ade_workspace_ref") or run.ade_workspace_ref,
                "coding_session_ref": meta.get("ade_session_ref") or run.coding_session_ref,
            }
        )
    )
    if spec.seed_binding is not None:
        try:
            seed_result = consume_verified_research_seed(
                spec=spec,
                store=runtime.store,
                spec_store=runtime.spec_store,
                sandbox=runtime.sandbox,
                worktree_path=wt_path,
                base_sha=base_sha,
                project_id=runtime.project_id,
                state_dir=runtime.store.db_path.parent,
            )
        except ResearchSeedError as exc:
            if exc.boundary_check is not None:
                run = runtime.store.update_run(
                    run.model_copy(update={"boundary_check": exc.boundary_check})
                )
                paused = runtime.pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                    reason=str(exc),
                    suggested_cli=runtime.build_retry_cli(spec.id),
                    handoff_stage=handoff_stage,
                    error_excerpt=str(exc),
                )
            else:
                paused = runtime.pause_cb(spec, run, str(exc), handoff_stage=handoff_stage)
            return paused, lessons, None, None, None
        if seed_result.applied:
            run = runtime.store.update_run(
                run.model_copy(update={"head_sha": seed_result.seed_commit_sha})
            )
            runtime.store.append_event(
                "research.seed_applied",
                (
                    f"Applied verified research seed from {spec.seed_binding.source_spec_id} "
                    f"onto initial checkout for {spec.id} ({seed_result.seed_commit_sha[:8]})."
                ),
                spec_id=spec.id,
                run_id=run.id,
                payload={
                    "project_id": runtime.project_id,
                    "spec_id": spec.id,
                    "source_spec_id": spec.seed_binding.source_spec_id,
                    "source_attempt_id": spec.seed_binding.source_attempt_id,
                    "seed_patch_sha": spec.seed_binding.seed_patch_sha,
                    "seed_commit_sha": seed_result.seed_commit_sha,
                    "base_oid": seed_result.base_oid,
                },
            )
    runtime.safe_report_worktree_status(
        wt_path, status="in_progress", comment=f"Coding started for {spec.id}."
    )

    drift_context = ""
    try:
        specs_by_id = (
            {item.id: item for item in runtime.spec_store.list_specs(include_archived=True)}
            if spec.depends_on
            else None
        )
        drift_report = probe_spec_drift(
            wt_path,
            spec,
            base_sha=base_sha,
            store=runtime.store,
            specs_by_id=specs_by_id,
        )
        drift_context = format_drift_context_for_coding(
            drift_report,
            allowed_paths_mode=runtime.config.boundary_policy.allowed_paths_mode,
        )
    except Exception:
        drift_context = ""

    run, ok = coding_executor.run_coding(
        spec=spec,
        run=run,
        worktree_path=wt_path,
        base_sha=base_sha,
        round_num=0,
        is_autofix=False,
        active_lessons=lessons,
        prior_findings=[],
        verify_failure_output="",
        immutability_guard=guard,
        runner=runtime.runner,
        stage="dispatch",
        session_ref=run.coding_session_ref,
        handoff_stage=handoff_stage,
        drift_context=drift_context,
        stop_event=stop_event,
    )
    if not ok:
        return run, lessons, None, None, None
    return run, lessons, wt_path, base_sha, guard


def open_pr_and_build_handoff(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    worktree_path: Path,
    branch_name: str,
    head_sha: str,
    coding_ms: int,
    local_review_ms: int,
    dispatch_rounds: int,
    lessons_used: list[str],
    ade_provider: str | None,
    ade_workspace_ref: str | None,
    ade_session_ref: str | None,
    reviewed_head_sha: str | None,
    review_profile: str | None,
    verify_profile: str | None,
    publish_state: bool,
    force_push: bool = True,
    expected_remote_sha: str | None = None,
    pr_report_ctx: PrReportContext | None = None,
) -> tuple[HandoffEnvelope, PullRequestInfo | None]:
    pr_info: PullRequestInfo | None = None
    pr_number: int | None = None
    pr_url: str | None = None
    create_pr = runtime.config.pr_creation_mode == PrCreationMode.LOCAL_BOT
    publication_host = runtime.git_ops.publish_candidate(
        worktree_path,
        branch_name,
        head_sha,
        force=force_push,
        expected_remote_sha=expected_remote_sha,
        handoff=runtime.handoff_enabled(),
        push_only=not create_pr,
    )
    if create_pr:
        pr_info = publication_host.ensure_pull_request(
            spec=spec,
            branch_name=branch_name,
            target_branch=spec.target_branch,
            head_sha=head_sha,
            body=render_pr_body(spec, ctx=pr_report_ctx, config=runtime.config.pr_report),
            force_push=force_push,
        )
        pr_number, pr_url = pr_info.number, pr_info.url
        runtime.safe_attach_worktree_reference(worktree_path, url=pr_info.url)

    meta = runtime.safe_get_worktree_metadata(worktree_path)
    envelope = HandoffEnvelope(
        project_id=runtime.project_id,
        spec_id=spec.id,
        spec_sha=compute_spec_sha(spec),
        owner=spec.owner,
        executor_host=runtime.config.resolved_host_id(),
        stage=HandoffStage.HANDOFF,
        state=HandoffState.READY_FOR_CONVERGE,
        branch_name=branch_name,
        pr_number=pr_number,
        pr_url=pr_url,
        head_sha=head_sha,
        reviewed_head_sha=reviewed_head_sha,
        review_profile=(
            review_profile or runtime.resolve_review_profile(stage="dispatch", spec=spec)
        ),
        verify_profile=verify_profile or runtime.resolve_verify_profile(spec, stage="dispatch"),
        dispatch_rounds=dispatch_rounds,
        coding_ms=coding_ms,
        local_review_ms=local_review_ms,
        lessons_used=list(dict.fromkeys(lessons_used)),
        ade_provider=ade_provider or meta.get("ade_provider"),
        ade_workspace_ref=ade_workspace_ref or meta.get("ade_workspace_ref"),
        ade_session_ref=ade_session_ref or meta.get("ade_session_ref"),
    )
    if publish_state and runtime.handoff_enabled():
        assert runtime.handoff_channel is not None
        envelope = runtime.handoff_channel.publish_envelope(envelope)
    return envelope, pr_info


def init_converge_run(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    branch_name: str,
    executor_host: str,
    claimed_run: RunRecord | None,
    handoff: HandoffEnvelope | None,
    pr: PullRequestInfo | None,
    resolved_lessons: list[Lesson],
) -> RunRecord:
    imported_ms = handoff.coding_ms if handoff is not None else 0
    imported_lessons = list(
        dict.fromkeys(
            [
                *(claimed_run.lessons_used if claimed_run else []),
                *(handoff.lessons_used if handoff else []),
            ]
        )
    )
    planned_lesson_ids = [item.id for item in resolved_lessons]
    pr_number = pr.number if pr is not None else (handoff.pr_number if handoff else None)
    pr_url = pr.url if pr is not None else (handoff.pr_url if handoff else None)
    head_sha = pr.head_sha if pr is not None else (handoff.head_sha if handoff else None)
    if claimed_run is not None:
        return runtime.store.update_run(
            claimed_run.model_copy(
                update={
                    "phase": RunPhase.IN_REVIEW,
                    "stage": RunStage.CONVERGE,
                    "branch_name": branch_name,
                    "pr_number": pr_number,
                    "pr_url": pr_url,
                    "head_sha": head_sha,
                    "ade_provider": handoff.ade_provider if handoff else claimed_run.ade_provider,
                    "ade_workspace_ref": (
                        handoff.ade_workspace_ref if handoff else claimed_run.ade_workspace_ref
                    ),
                    "coding_session_ref": (
                        handoff.ade_session_ref if handoff else claimed_run.coding_session_ref
                    ),
                    "lessons_used": imported_lessons,
                    "coding_ms": imported_ms,
                }
            )
        )
    run = RunRecord(
        id=runtime.store.next_run_id(),
        spec_id=spec.id,
        phase=RunPhase.IN_REVIEW,
        stage=RunStage.CONVERGE,
        branch_name=branch_name,
        target_branch=spec.target_branch,
        pr_number=pr_number,
        pr_url=pr_url,
        head_sha=head_sha,
        max_autofix_rounds=runtime.config.max_autofix_rounds,
        executor_host=executor_host,
        ade_provider=handoff.ade_provider if handoff else None,
        ade_workspace_ref=handoff.ade_workspace_ref if handoff else None,
        coding_session_ref=handoff.ade_session_ref if handoff else None,
        lessons_used=imported_lessons,
        coding_ms=imported_ms,
    )
    runtime.store.create_run(run)
    runtime.store.append_event(
        "run.started",
        f"Started converge run {run.id} for {spec.id}.",
        spec_id=spec.id,
        run_id=run.id,
        payload={
            "stage": RunStage.CONVERGE.value,
            "branch": branch_name,
            "pr_number": run.pr_number,
            "executor_host": executor_host,
            "imported_coding_ms": imported_ms,
            "lessons": imported_lessons,
            "planned_lessons": planned_lesson_ids,
        },
    )
    return run
