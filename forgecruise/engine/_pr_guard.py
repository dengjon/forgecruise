"""Shared PR identity and publication checks for landing and recovery."""

import contextlib
from pathlib import Path

from forgecruise.engine._runtime import EngineRuntime
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    PullRequestInfo,
    PullRequestState,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecKind,
    StepKind,
    StepOutcomeCode,
    StepStatus,
    utc_now_iso,
)
from forgecruise.workspace import WorkspaceError


def validate_pr_branch_identity(
    spec: SpecContract | RunRecord, branch: str, pr: PullRequestInfo
) -> str | None:
    if pr.target_branch != spec.target_branch or (pr.branch_name and pr.branch_name != branch):
        return (
            f"PR #{pr.number} branch mismatch: expected {branch!r} -> {spec.target_branch!r}, "
            f"got {pr.branch_name!r} -> {pr.target_branch!r}."
        )
    return None


def pre_merge_error(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    number: int,
    pr: PullRequestInfo | None,
) -> str | None:
    """Recheck the exact PR after trial verification while the landing lock is held."""
    if spec.kind == SpecKind.SPIKE:
        return f"Refusing to merge non-mergeable SPIKE {spec.id}."
    if pr is None or pr.number != number or pr.state != PullRequestState.OPEN:
        return f"Cannot confirm open PR #{number} immediately before merge."
    if reason := validate_pr_branch_identity(spec, run.branch_name, pr):
        return reason
    if (
        not run.head_sha
        or runtime.resolve_live_pr_head_sha(run.branch_name, pr) != run.head_sha
        or (pr.head_sha and pr.head_sha != run.head_sha)
    ):
        return f"PR #{number} head_sha changed before merge."
    if runtime.has_stale_spike_approval(spec, run, pr):
        return (
            f"PR #{number} approval predates SPIKE conversion for {spec.id}; "
            "fresh human PR approval required."
        )
    if not runtime.is_pr_ready_to_merge(spec.target_branch, pr):
        return f"PR #{number} no longer ready to merge."
    return None


def external_merge_error(
    runtime: EngineRuntime, spec: SpecContract | None, run: RunRecord, pr: PullRequestInfo
) -> str | None:
    if pr.state != PullRequestState.MERGED:
        return f"PR #{pr.number} has no confirmed merge."
    reason = validate_pr_branch_identity(spec or run, run.branch_name, pr)
    if reason:
        return reason
    if (run.pr_number is not None and run.pr_number != pr.number) or (
        pr.head_sha and run.head_sha and pr.head_sha != run.head_sha
    ):
        return f"PR #{pr.number} merged at an unexpected identity or head SHA"
    if isinstance(runtime.host, LocalGitAdapter) and (
        runtime.handoff_enabled() or runtime.has_target_origin()
    ):
        ref = f"refs/remotes/origin/{pr.target_branch}"
        if pr.merge_sha:
            try:
                with runtime.repo_locks.git_admin():
                    runtime.git_ops.run_git(
                        ["fetch", "origin", f"+refs/heads/{pr.target_branch}:{ref}"],
                        allow_network=True,
                        check=True,
                    )
                    if (
                        runtime.git_ops.run_git(
                            ["merge-base", "--is-ancestor", pr.merge_sha, ref], check=False
                        ).returncode
                        == 0
                    ):
                        return None
            except WorkspaceError as exc:
                return f"Cannot verify local merge on origin/{pr.target_branch}: {exc}"
        return f"Local merge {pr.merge_sha} is not confirmed on origin/{pr.target_branch}."
    return None


def record_external_merge(
    runtime: EngineRuntime, spec: SpecContract, run: RunRecord, pr: PullRequestInfo
) -> RunRecord:
    """Record an already-merged external PR immediately as `RunPhase.MERGED`."""
    if reason := external_merge_error(runtime, spec, run, pr):
        if run.phase == RunPhase.NEEDS_HUMAN and run.status_reason == reason:
            return run
        return runtime.pause_cb(spec, run, reason)
    now = utc_now_iso()
    merge_sha = (pr.merge_sha or "").strip() or "merged"
    is_spike = spec.kind == SpecKind.SPIKE
    if is_spike:
        violation_msg = (
            f"WARNING [spike_external_merge_violation]: Non-mergeable SPIKE {spec.id} "
            f"(PR #{pr.number}) was externally merged into {spec.target_branch} "
            f"({merge_sha[:8]}) outside ForgeCruise."
        )
        runtime.record_step(
            run.id,
            run.autofix_round,
            StepKind.MERGE,
            StepStatus.FAILED,
            violation_msg,
            outcome_code="spike_external_merge_violation",
            duration_ms=0,
            duration_measured=False,
        )
    else:
        runtime.record_step(
            run.id,
            run.autofix_round,
            StepKind.MERGE,
            StepStatus.PASSED,
            f"Observed PR #{pr.number} already merged into {spec.target_branch}",
            outcome_code=StepOutcomeCode.PASSED.value,
            duration_ms=0,
            duration_measured=False,
        )
    if run.worktree_path:
        runtime.safe_report_worktree_status(
            run.worktree_path,
            status="completed",
            comment=(
                f"SPIKE external merge violation: PR #{pr.number} merged into {spec.target_branch}."
                if is_spike
                else f"PR #{pr.number} merged into {spec.target_branch}."
            ),
        )
        runtime.sandbox.cleanup_worktree(Path(run.worktree_path))
    finished = runtime.store.update_run(
        run.model_copy(
            update={
                "phase": RunPhase.MERGED,
                "pr_approved": not is_spike,
                "merge_sha": merge_sha,
                "needs_human_gate": None,
                "had_human_intervention": True if is_spike else run.had_human_intervention,
                "status_reason": (
                    f"External merge violation (spike_external_merge_violation): non-mergeable "
                    f"SPIKE PR #{pr.number} was merged into {spec.target_branch} outside "
                    "ForgeCruise."
                    if is_spike
                    else f"PR #{pr.number} merged into {spec.target_branch}."
                ),
                "suggested_cli": None,
                "finished_at": now,
            }
        )
    )
    if is_spike:
        runtime.store.append_event(
            "spike_external_merge_violation",
            (
                f"Non-mergeable SPIKE {spec.id} (PR #{pr.number}) was externally merged "
                f"into {spec.target_branch} ({merge_sha[:8]}) outside ForgeCruise."
            ),
            spec_id=spec.id,
            run_id=run.id,
            payload={
                "merge_sha": merge_sha,
                "pr_number": pr.number,
                "target_branch": spec.target_branch,
                "spec_kind": spec.kind.value,
            },
        )
    else:
        runtime.store.append_event(
            "run.merged",
            f"Observed PR #{pr.number} for {spec.id} merged into {spec.target_branch}.",
            spec_id=spec.id,
            run_id=run.id,
            payload={"merge_sha": merge_sha, "pr_number": pr.number},
        )
    runtime.finalize_archived_spec(spec.id, spec=spec, run=finished)
    with contextlib.suppress(Exception):
        runtime.sync_specs()
    return finished
