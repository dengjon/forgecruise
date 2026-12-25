"""Promotion envelope digest, merge-base hook, convergence landing, and boundary-resume helpers."""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from forgecruise.engine._coding import SpecImmutabilityGuard
from forgecruise.engine._pr_guard import validate_pr_branch_identity
from forgecruise.engine._review_ops import guard_final_audit_before_land
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.engine.convergence import ConvergenceConfig, ConvergenceLoop
from forgecruise.engine.merge_queue import MergeQueue
from forgecruise.models import (
    BaseSyncStrategy,
    HandoffStage,
    NeedsHumanGate,
    PathBoundaryCheck,
    PullRequestInfo,
    ReviewFinding,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecStatus,
    StepKind,
    StepStatus,
    compute_spec_sha,
)
from forgecruise.review import build_issue_ledger
from forgecruise.specs import _exact_spec_id_in_text

if TYPE_CHECKING:
    from forgecruise.engine.promotion import PromotionCoordinator


def resolve_remote_branch_sha(runtime: EngineRuntime, branch: str) -> str | None:
    """Return lowercase SHA of `refs/remotes/origin/<branch>` if present, else `None`."""
    proc = runtime.run_target_git(
        ["rev-parse", "--verify", f"refs/remotes/origin/{branch}"],
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip().lower()
    return None


def lookup_paused_promote_from_remote_sha(runtime: EngineRuntime, run: RunRecord) -> str | None:
    """Return pinned `origin/<promote_from>` SHA from the matching Gate #2 pause event."""
    events = runtime.store.list_events_by_types(["run.needs_human"], run_ids=[run.id])
    for ev in reversed(events):
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        if payload.get("pause_revision") != run.pause_revision:
            continue
        if payload.get("gate") != NeedsHumanGate.PATH_BOUNDARY_VIOLATION.value:
            continue
        raw_remote = payload.get("promote_from_remote_sha")
        if isinstance(raw_remote, str) and raw_remote.strip():
            return raw_remote.strip().lower()
        break
    return None


def check_promotion_source_drift(
    runtime: EngineRuntime,
    spec: SpecContract,
    *,
    wt_path: Path,
    worktree_head_sha: str,
    paused_remote_source_sha: str | None = None,
) -> str | None:
    """Detect external `promote_from` or `origin/<promote_from>` ref drift vs paused worktree."""
    if not spec.promote_from:
        return f"Promotion Spec {spec.id} is missing promote_from."
    normalized_head = worktree_head_sha.strip().lower()
    live_source_sha = runtime.resolve_target_branch_sha(spec.promote_from).strip().lower()
    if live_source_sha != normalized_head:
        # Allow local unpushed merge_base/Auto-Fix commits on promote_from when the live source
        # tip is strictly an ancestor of the paused local HEAD; reject any external drift.
        src_anc = runtime.run_target_git(
            ["merge-base", "--is-ancestor", live_source_sha, normalized_head],
            cwd=wt_path,
            check=False,
        )
        if src_anc.returncode != 0:
            return (
                f"Promotion source branch {spec.promote_from!r} drifted "
                f"(expected {normalized_head}, live {live_source_sha})."
            )

    live_remote_sha = resolve_remote_branch_sha(runtime, spec.promote_from)
    if paused_remote_source_sha is not None:
        pinned_remote = paused_remote_source_sha.strip().lower()
        if live_remote_sha is None:
            return (
                f"Promotion remote source ref 'origin/{spec.promote_from}' disappeared since "
                f"Gate #2 pause (pinned {pinned_remote})."
            )
        if live_remote_sha != pinned_remote:
            return (
                f"Promotion remote source ref 'origin/{spec.promote_from}' drifted since "
                f"Gate #2 pause (pinned {pinned_remote}, live {live_remote_sha})."
            )
    if live_remote_sha is not None and live_remote_sha != normalized_head:
        rem_anc = runtime.run_target_git(
            ["merge-base", "--is-ancestor", live_remote_sha, normalized_head],
            cwd=wt_path,
            check=False,
        )
        if rem_anc.returncode != 0:
            return (
                f"Promotion remote source ref 'origin/{spec.promote_from}' drifted "
                f"(expected {normalized_head}, live {live_remote_sha})."
            )
    return None


def _prior_promoted_source_heads_for_runtime(
    runtime: EngineRuntime,
    source_branch: str,
    target_branch: str,
    all_specs: list[SpecContract],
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
        for run in runtime.store.list_runs(spec_id=other.id, phases=[RunPhase.MERGED]):
            if run.head_sha and run.head_sha not in heads:
                heads.append(run.head_sha)
    return heads


def select_unpromoted_members_for_runtime(
    runtime: EngineRuntime,
    spec: SpecContract,
    all_specs: list[SpecContract],
    *,
    source_sha: str | None = None,
    target_sha: str | None = None,
) -> list[SpecContract]:
    """Return ONLY `MERGED` member Specs unmerged on `target..source` for exact SHAs."""
    if not spec.promote_from:
        return []
    source_branch, target_branch = spec.promote_from, spec.target_branch
    eff_target_sha = (
        target_sha.strip()
        if target_sha is not None and target_sha.strip()
        else runtime.resolve_target_branch_sha(target_branch)
    )
    eff_source_sha = (
        source_sha.strip()
        if source_sha is not None and source_sha.strip()
        else runtime.resolve_target_branch_sha(source_branch)
    )
    prior_heads = _prior_promoted_source_heads_for_runtime(
        runtime, source_branch, target_branch, all_specs
    )

    def _commit_exists(sha: str) -> bool:
        return (
            runtime.run_target_git(["rev-parse", "--verify", f"{sha}^{{commit}}"]).returncode == 0
        )

    def _is_ancestor(ancestor: str, descendant: str) -> bool:
        return (
            runtime.run_target_git(
                ["merge-base", "--is-ancestor", ancestor, descendant], check=False
            ).returncode
            == 0
        )

    log_args = [
        "log",
        "--format=%s",
        eff_source_sha,
        f"^{eff_target_sha}",
        *(f"^{p}" for p in prior_heads if _commit_exists(p)),
    ]
    log_proc = runtime.run_target_git(log_args, check=False)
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
        runs = runtime.store.list_runs(spec_id=member.id, phases=[RunPhase.MERGED])
        merge_sha = runs[0].merge_sha if runs else None
        if merge_sha and merge_sha != "merged":
            if _is_ancestor(merge_sha, eff_target_sha):
                continue
            if any(_is_ancestor(merge_sha, p_head) for p_head in prior_heads):
                continue
            if _is_ancestor(merge_sha, eff_source_sha):
                unpromoted.append(member)
            continue
        if _exact_spec_id_in_text(member.id, unmerged_subjects):
            unpromoted.append(member)
    return unpromoted


def build_promotion_envelope_contract(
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


def compute_promotion_envelope_and_digest_for_runtime(
    runtime: EngineRuntime,
    spec: SpecContract,
    *,
    source_sha: str,
    target_sha: str,
    audit_base_sha: str,
) -> tuple[list[SpecContract], SpecContract, str]:
    """Rebuild unmerged-member envelope and compute ref-bound Promotion envelope digest."""
    norm_target_sha = target_sha.strip().lower()
    all_specs = runtime.spec_store.list_specs(include_archived=True)
    unpromoted = select_unpromoted_members_for_runtime(
        runtime,
        spec,
        all_specs,
        source_sha=source_sha.strip().lower(),
        target_sha=norm_target_sha,
    )
    envelope_spec = build_promotion_envelope_contract(spec, unpromoted)
    payload = {
        "spec_sha": compute_spec_sha(spec),
        "envelope_sha": compute_spec_sha(envelope_spec),
        "source_branch": spec.promote_from,
        "target_branch": spec.target_branch,
        "target_sha": norm_target_sha,
        "audit_base_sha": audit_base_sha,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return unpromoted, envelope_spec, digest


def compute_promotion_envelope_and_digest(
    coordinator: PromotionCoordinator,
    spec: SpecContract,
    *,
    source_sha: str,
    target_sha: str,
    audit_base_sha: str,
) -> tuple[list[SpecContract], SpecContract, str]:
    """Rebuild unmerged-member envelope and compute ref-bound Promotion envelope digest."""
    norm_target_sha = target_sha.strip().lower()
    all_specs = coordinator.runtime.spec_store.list_specs(include_archived=True)
    unpromoted = coordinator.select_unpromoted_members(
        spec,
        all_specs,
        source_sha=source_sha.strip().lower(),
        target_sha=norm_target_sha,
    )
    envelope_spec = coordinator.build_promotion_envelope(spec, unpromoted)
    payload = {
        "spec_sha": compute_spec_sha(spec),
        "envelope_sha": compute_spec_sha(envelope_spec),
        "source_branch": spec.promote_from,
        "target_branch": spec.target_branch,
        "target_sha": norm_target_sha,
        "audit_base_sha": audit_base_sha,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return unpromoted, envelope_spec, digest


def build_promotion_merge_base_hook(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    wt_path: Path,
    source_branch: str,
    target_branch: str,
    envelope_spec: SpecContract,
    promo_digest: str,
    handoff_stage: HandoffStage,
    resolve_promo_digest: Callable[[str, str], str] | None = None,
) -> object:
    """Return pre-commit `merge_base` synchronization hook for `PromotionCoordinator`."""

    def _merge_base_hook(
        cur_base: str, cur_head: str, cur_run: RunRecord, cur_b: PathBoundaryCheck
    ) -> tuple[bool, str, str, RunRecord, PathBoundaryCheck]:
        if spec.base_sync_strategy != BaseSyncStrategy.MERGE_BASE:
            return True, cur_base, cur_head, cur_run, cur_b
        ok, n_base, n_head = runtime.sandbox.merge_target_into_worktree(wt_path, target_branch)
        if not ok:
            reason = (
                f"Failed to merge {target_branch!r} into {source_branch!r} "
                "during base_sync_strategy=merge_base."
            )
            return (
                False,
                cur_base,
                cur_head,
                runtime.pause_cb(spec, cur_run, reason, handoff_stage=handoff_stage),
                cur_b,
            )
        if n_head == cur_head:
            return True, cur_base, cur_head, cur_run, cur_b
        live_digest = (
            resolve_promo_digest(n_base, n_head)
            if resolve_promo_digest is not None
            else promo_digest
        )
        cur_run = runtime.store.update_run(
            cur_run.model_copy(update={"base_sha": n_base, "head_sha": n_head})
        )
        re_b = runtime.check_path_boundaries(
            wt_path,
            n_base,
            envelope_spec,
            grant=cur_run.boundary_approval,
            spec_sha=live_digest,
            active_spec=spec,
        )
        cur_run = runtime.store.update_run(
            cur_run.model_copy(update={"changed_files": re_b.changed_files, "boundary_check": re_b})
        )
        if not re_b.passed:
            runtime.record_step(cur_run.id, 0, StepKind.PATH_CHECK, StepStatus.FAILED, re_b.reason)
            paused = runtime.pause_path(
                spec,
                cur_run,
                re_b.reason,
                handoff_stage=handoff_stage,
                boundary_check=re_b,
                spec_sha=live_digest,
            )
            return False, n_base, n_head, paused, re_b
        return True, n_base, n_head, cur_run, re_b

    return _merge_base_hook


def converge_and_land_promotion(
    coordinator: PromotionCoordinator,
    *,
    runtime: EngineRuntime,
    convergence: ConvergenceLoop,
    merge_queue: MergeQueue,
    spec: SpecContract,
    run: RunRecord,
    wt_path: Path,
    audit_base_sha: str,
    merge_base_sha: str,
    unpromoted: list[SpecContract],
    envelope_spec: SpecContract,
    promo_digest: str,
    verify_cmd: str,
    max_rounds: int,
    guard: SpecImmutabilityGuard,
    pre_commit_hook: object = None,
    initial_pr: PullRequestInfo | None = None,
    initial_round: int = 0,
    initial_prev_head_sha: str | None = None,
    initial_frozen_ledger: list[ReviewFinding] | None = None,
    stop_event: threading.Event | None = None,
) -> RunRecord:
    """Shared Promotion convergence, Gate #4 check, final-audit guard, and `MergeQueue.land()`."""
    h_stage = HandoffStage.CONVERGE
    target_branch = spec.target_branch
    lessons = runtime.lesson_provider(envelope_spec)
    conv_cfg = ConvergenceConfig(
        stage="converge",
        handoff_stage=h_stage,
        max_autofix_rounds=max_rounds,
        verify_cmd=verify_cmd,
        coding_runner=runtime.converge_runner,
        review_runner=runtime.converge_review_runner,
        sync_pr=True,
        check_remote_ci=True,
        force_push=False,
        commit_round0=False,
        skip_review=not spec.integration_review,
        verify_with_trial_merge=(spec.base_sync_strategy == BaseSyncStrategy.TRIAL_MERGE),
        allow_autofix=runtime.config.promotion_autofix,
        post_review_comments=True,
        pr_body_renderer=lambda pr_ctx: coordinator.render_promotion_pr_body(
            spec, unpromoted, ctx=pr_ctx
        ),
        review_label="Holistic Promotion Review",
        commit_scope="promotion",
    )

    def _resolve_live_promo_digest(cur_base: str, cur_head: str) -> str:
        _, _, live_digest = compute_promotion_envelope_and_digest(
            coordinator,
            spec,
            source_sha=cur_head,
            target_sha=runtime.resolve_target_branch_sha(target_branch),
            audit_base_sha=cur_base,
        )
        return live_digest

    outcome = convergence.run(
        spec=spec,
        run=run,
        worktree_path=wt_path,
        base_sha=audit_base_sha,
        cfg=conv_cfg,
        active_lessons=lessons,
        immutability_guard=guard,
        boundary_spec=envelope_spec,
        boundary_spec_sha=promo_digest,
        boundary_spec_sha_resolver=_resolve_live_promo_digest,
        initial_pr=initial_pr,
        initial_round=initial_round,
        initial_prev_head_sha=initial_prev_head_sha,
        initial_frozen_ledger=initial_frozen_ledger,
        pre_commit_hook=pre_commit_hook,
        stop_event=stop_event,
    )
    if not outcome.passed:
        return outcome.run
    if outcome.external_merge_pr is not None:
        return merge_queue.record_external_merge(spec, outcome.run, outcome.external_merge_pr)

    assert outcome.pr is not None
    if identity_error := validate_pr_branch_identity(spec, outcome.run.branch_name, outcome.pr):
        return runtime.pause_cb(spec, outcome.run, identity_error, handoff_stage=h_stage)
    head = outcome.run.head_sha
    head_lag = bool(head and outcome.pr.head_sha and outcome.pr.head_sha != head)
    if head_lag or not runtime.is_pr_ready_to_merge(target_branch, outcome.pr):
        is_prot = runtime.config.is_protected_branch(target_branch)
        reason = (
            f"All promotion checks and holistic review passed; awaiting human PR "
            f"approval on protected branch {target_branch!r} (PR #{outcome.pr.number})."
            if is_prot
            else f"Waiting for CI checks to pass on {target_branch!r} "
            f"(PR #{outcome.pr.number}, checks={outcome.pr.checks_status.value})."
        )
        cli = (
            f"forgecruise pr approve {spec.id}{runtime.cli_flag}"
            if is_prot
            else f"forgecruise run once --spec {spec.id}{runtime.cli_flag}"
        )
        return runtime.pause_needs_human(
            spec=spec,
            run=outcome.run,
            gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
            reason=reason,
            suggested_cli=cli,
            handoff_stage=h_stage,
        )
    if paused := guard_final_audit_before_land(
        runtime, spec, outcome.run, outcome.pr.number, h_stage
    ):
        return paused
    land_base = merge_base_sha if outcome.base_sha == audit_base_sha else outcome.base_sha
    return merge_queue.land(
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


def resume_promotion_after_boundary_approval(
    coordinator: PromotionCoordinator,
    *,
    runtime: EngineRuntime,
    convergence: ConvergenceLoop,
    merge_queue: MergeQueue,
    spec: SpecContract,
    run: RunRecord,
    initial_prev_head_sha: str | None = None,
    stop_event: threading.Event | None = None,
) -> RunRecord:
    """Resume a Promotion Spec cleanly after a Promotion-level `BoundaryApprovalGrant`."""
    if not spec.promote_from:
        raise ValueError(f"Spec {spec.id} is not a Promotion Spec (promote_from is unset)")
    if not run.worktree_path or not run.base_sha:
        return runtime.pause_cb(
            spec,
            run,
            f"Cannot resume Promotion {spec.id} ({run.id}): missing retained worktree or base.",
            handoff_stage=HandoffStage.CONVERGE,
        )
    wt_path = Path(run.worktree_path)
    runtime.fetch_target_origin()
    if runtime.handoff_enabled():
        runtime.sync_local_target_branch_from_origin(spec.target_branch)
    live_head = runtime.sandbox.get_head_sha(wt_path)
    paused_remote_source_sha = lookup_paused_promote_from_remote_sha(runtime, run)
    if drift_reason := check_promotion_source_drift(
        runtime,
        spec,
        wt_path=wt_path,
        worktree_head_sha=live_head,
        paused_remote_source_sha=paused_remote_source_sha,
    ):
        invalidated = runtime.store.update_run(run.model_copy(update={"boundary_approval": None}))
        runtime.record_step(
            invalidated.id,
            invalidated.autofix_round,
            StepKind.PATH_CHECK,
            StepStatus.FAILED,
            drift_reason,
        )
        return runtime.pause_cb(
            spec,
            invalidated,
            (
                f"Promotion boundary grant invalidated: {drift_reason} "
                "Retry to audit the updated branch."
            ),
            handoff_stage=HandoffStage.CONVERGE,
        )
    unpromoted, envelope_spec, promo_digest = compute_promotion_envelope_and_digest(
        coordinator,
        spec,
        source_sha=live_head,
        target_sha=runtime.resolve_target_branch_sha(spec.target_branch),
        audit_base_sha=run.base_sha,
    )
    existing_pr = (
        runtime.safe_get_pull_request(
            branch_name=run.branch_name,
            pr_number=run.pr_number,
            spec_id=spec.id,
            run_id=run.id,
        )
        if run.pr_number is not None
        else None
    )
    frozen_ledger = (
        build_issue_ledger(runtime.store.list_findings(run.id, round_num=run.autofix_round - 1))
        if run.autofix_round > 0
        else []
    )

    def _resolve_promo_digest(cur_base: str, cur_head: str) -> str:
        _, _, live_digest = compute_promotion_envelope_and_digest(
            coordinator,
            spec,
            source_sha=cur_head,
            target_sha=runtime.resolve_target_branch_sha(spec.target_branch),
            audit_base_sha=cur_base,
        )
        return live_digest

    merge_base_hook = build_promotion_merge_base_hook(
        runtime,
        spec=spec,
        wt_path=wt_path,
        source_branch=spec.promote_from,
        target_branch=spec.target_branch,
        envelope_spec=envelope_spec,
        promo_digest=promo_digest,
        handoff_stage=HandoffStage.CONVERGE,
        resolve_promo_digest=_resolve_promo_digest,
    )
    return converge_and_land_promotion(
        coordinator,
        runtime=runtime,
        convergence=convergence,
        merge_queue=merge_queue,
        spec=spec,
        run=run,
        wt_path=wt_path,
        audit_base_sha=run.base_sha,
        merge_base_sha=runtime.sandbox.resolve_base_sha(wt_path, spec.target_branch),
        unpromoted=unpromoted,
        envelope_spec=envelope_spec,
        promo_digest=promo_digest,
        verify_cmd=runtime.resolve_verify_cmd(spec, stage="converge"),
        max_rounds=(runtime.config.max_autofix_rounds if runtime.config.promotion_autofix else 0),
        guard=SpecImmutabilityGuard(runtime.spec_store, spec, target_repo_root=runtime.repo_root),
        pre_commit_hook=merge_base_hook,
        initial_pr=existing_pr,
        initial_round=run.autofix_round,
        initial_prev_head_sha=initial_prev_head_sha,
        initial_frozen_ledger=frozen_ledger,
        stop_event=stop_event,
    )
