"""Scratch trial-merge and freshness-mergeability helpers for `MergeQueue`."""

from __future__ import annotations

import contextlib
import inspect
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Literal

from forgecruise.engine._helpers import (
    VerifyProfileError,
    _excerpt,
    _format_local_verify_failure,
    call_with_optional_stop_event,
    elapsed_ms_since,
    extract_verify_timeout_reason,
    format_verify_commands,
    format_verify_timeout_tag,
    is_interrupted_exception,
    requires_human_approval,
    run_verify_commands_supervised,
)
from forgecruise.engine._pr_guard import pre_merge_error, validate_pr_branch_identity
from forgecruise.engine._runtime import (
    PENDING_VERIFY_PROFILE_ERROR,
    EngineRuntime,
    MergeTrial,
)
from forgecruise.engine._runtime import MergeConflictInfo as MergeConflictInfo
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CheckStatus,
    CommandExecutionResult,
    ControlIntentKind,
    HandoffStage,
    MergeStrategy,
    NeedsHumanGate,
    PathBoundaryCheck,
    PullRequestInfo,
    PullRequestState,
    RunPhase,
    RunRecord,
    SpecContract,
    StepKind,
    StepOutcomeCode,
    StepStatus,
    compute_spec_sha,
    utc_now_iso,
)
from forgecruise.projections import redact_text
from forgecruise.workspace import (
    GitWorktreeSandbox,
    TransientVerifyFailure,
    VerifyContext,
    WorkspaceError,
    extract_transient_verify_failure,
    verify_infra_error,
)


def is_pr_checks_and_approval_ready(
    runtime: EngineRuntime, target_branch: str, pr: PullRequestInfo
) -> bool:
    """Return True when non-mergeability PR gates (CI checks + approval) pass."""
    if runtime.config.is_protected_branch(target_branch):
        return pr.approved and pr.checks_status == CheckStatus.PASSED
    if requires_human_approval(runtime.config, target_branch) and not pr.approved:
        return False
    if runtime.config.require_checks_on_unprotected:
        return pr.checks_status == CheckStatus.PASSED
    return pr.checks_status != CheckStatus.FAILED


def validate_in_lock_pr_before_drift(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    pr_number: int,
    pr: PullRequestInfo | None,
) -> str | None:
    """Validate in-lock PR identity, open state, head_sha, and non-mergeability gates."""
    if pr is None or pr.number != pr_number or pr.state != PullRequestState.OPEN:
        return f"Cannot confirm open PR #{pr_number} immediately before merge."
    if reason := validate_pr_branch_identity(spec, run.branch_name, pr):
        return reason
    if (
        not run.head_sha
        or runtime.resolve_live_pr_head_sha(run.branch_name, pr) != run.head_sha
        or (pr.head_sha and pr.head_sha != run.head_sha)
    ):
        return f"PR #{pr_number} head_sha changed before merge."
    if not is_pr_checks_and_approval_ready(runtime, spec.target_branch, pr):
        return f"PR #{pr_number} no longer ready to merge."
    return None


def check_pr_already_merged_in_lock(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    pr_number: int,
) -> PullRequestInfo | None:
    """Return `PullRequestInfo` if `pr_number` is already merged before re-probing drift."""
    fetched = runtime.safe_get_pull_request(
        branch_name=run.branch_name,
        pr_number=pr_number,
        spec_id=spec.id,
        run_id=run.id,
    )
    if (
        fetched is not None
        and fetched.number == pr_number
        and fetched.state == PullRequestState.MERGED
    ):
        return fetched
    return None


def is_target_unchanged(
    runtime: EngineRuntime,
    effective_base_sha: str | None,
    cur_target_sha: str,
    branch_name: str,
    head_sha: str | None,
) -> bool:
    if effective_base_sha is not None and cur_target_sha == effective_base_sha:
        return True
    if head_sha:
        proc = runtime.run_target_git(
            ["merge-base", "--is-ancestor", cur_target_sha, head_sha], check=False
        )
        return proc.returncode == 0
    return runtime.sandbox.is_ancestor(cur_target_sha, branch_name)


def check_freshness_mergeability(
    runtime: EngineRuntime,
    branch_name: str,
    target_branch: str,
    cur_target_sha: str,
    head_sha: str | None,
) -> tuple[bool, list[str], str | None]:
    """Classify pinned `(cur_target_sha, head_sha)` mergeability using NUL `merge-tree`."""
    resolved_head = (head_sha or "").strip()
    if not resolved_head:
        try:
            resolved_head = runtime.sandbox.resolve_branch_sha(branch_name)
        except WorkspaceError as exc:
            return False, [], f"Missing head commit for {branch_name!r}: {exc}"
    if not cur_target_sha.strip():
        return False, [], f"Missing target commit SHA for {target_branch!r}."

    probe = runtime.sandbox.probe_merge_tree(cur_target_sha, resolved_head)
    if probe.status == "clean":
        return True, [], None
    if probe.status == "conflict":
        return False, list(probe.conflict_files), None
    return False, [], probe.error or "git merge-tree failed"


def _execute_scratch_trial_merge(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    worktree_path: Path | None,
    cur_target_sha: str,
    head_sha: str | None,
    verify_cmd: str | Sequence[str],
    *,
    verify_context: VerifyContext | None = None,
    timeout_sec: int | None = None,
    stop_event: threading.Event | None = None,
) -> CommandExecutionResult:
    commands = (verify_cmd,) if isinstance(verify_cmd, str) else tuple(verify_cmd)
    display_cmd = format_verify_commands(commands)
    if isinstance(runtime.sandbox, GitWorktreeSandbox) and head_sha:
        git_sandbox = runtime.sandbox
        return run_verify_commands_supervised(
            commands,
            run_one=lambda cmd, step_timeout: call_with_optional_stop_event(
                git_sandbox.run_detached_trial_merge_verify,
                head_sha,
                cur_target_sha,
                spec.target_branch,
                cmd,
                stop_event=stop_event,
                verify_context=verify_context,
                timeout_sec=step_timeout,
            ),
            timeout_sec=timeout_sec,
            stop_event=stop_event,
            display_command=display_cmd,
        )
    temp_wt: Path | None = None
    wt = worktree_path
    if wt is None or not wt.exists():
        try:
            temp_wt, _base = runtime.sandbox.checkout_existing_branch(
                spec.id, run.branch_name, spec.target_branch
            )
            wt = temp_wt
        except WorkspaceError as exc:
            return CommandExecutionResult(
                command=display_cmd,
                exit_code=1,
                stderr=f"Failed to prepare worktree for trial-merge verify: {exc}",
                duration_ms=0,
            )
    try:
        if head_sha and runtime.sandbox.get_head_sha(wt) != head_sha:
            return CommandExecutionResult(
                command=display_cmd,
                exit_code=1,
                duration_ms=0,
                stderr="Trial checkout differs from reviewed PR head",
            )
        return run_verify_commands_supervised(
            commands,
            run_one=lambda cmd, step_timeout: call_with_optional_stop_event(
                runtime.sandbox.run_verify_with_trial_merge,
                wt,
                spec.target_branch,
                cmd,
                stop_event=stop_event,
                verify_context=verify_context,
                timeout_sec=step_timeout,
            ),
            timeout_sec=timeout_sec,
            stop_event=stop_event,
            display_command=display_cmd,
        )
    finally:
        if temp_wt is not None:
            runtime.sandbox.cleanup_worktree(temp_wt)


def _run_trial_merge_verify_with_timeout(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    worktree_path: Path | None,
    cur_target_sha: str,
    head_sha: str | None,
    verify_cmd: str | Sequence[str],
    round_num: int,
    *,
    trial: MergeTrial | None = None,
    stop_event: threading.Event | None = None,
) -> tuple[
    RunRecord,
    bool,
    str,
    TransientVerifyFailure | None,
    Literal["idle", "ceiling"] | None,
    Callable[[], bool] | None,
]:
    pre_forced_profile = runtime.get_forced_verify_profile(spec.id)
    verify_plan = runtime.resolve_verify_plan(
        spec, stage="converge", forced_verify_profile=pre_forced_profile
    )
    if isinstance(verify_cmd, str):
        if verify_plan.escalated or verify_cmd == verify_plan.display_command:
            verify_commands = verify_plan.commands
        else:
            verify_commands = (verify_cmd,)
    else:
        verify_commands = tuple(verify_cmd)
    display_cmd = format_verify_commands(verify_commands)
    step = runtime.record_step(
        run.id,
        round_num,
        StepKind.VERIFY,
        StepStatus.RUNNING,
        (
            f"Re-verifying via trial-merge with updated {spec.target_branch!r} "
            f"({cur_target_sha[:8]}): {display_cmd}"
        ),
        finished=False,
        duration_measured=False,
    )
    trial_t0 = time.monotonic()
    effective_head_sha = (head_sha or run.head_sha or "").strip()
    verify_profile_name = verify_plan.profile_name or "default"
    if effective_head_sha:
        runtime.safe_publish_commit_status(
            effective_head_sha,
            "pending",
            description=f"Running trial-merge verification ({display_cmd})",
            target_branch=spec.target_branch,
            target_sha=cur_target_sha,
            profile_name=verify_profile_name,
            spec_id=spec.id,
            run_id=run.id,
        )
    verify_ctx = runtime.build_verify_context(
        spec,
        base_sha=cur_target_sha,
        target_sha=cur_target_sha,
        head_sha=head_sha or run.head_sha,
        verify_stage="merge_trial",
        forced_verify_profile=pre_forced_profile,
    )
    verify_timeout_sec = verify_plan.timeout_sec
    try:
        if trial is not None:
            trial_arg: str | Sequence[str] = (
                verify_commands[0] if len(verify_commands) == 1 else verify_commands
            )
            res = runtime.verify_merge_trial(
                trial,
                trial_arg,
                stop_event=stop_event,
                verify_context=verify_ctx,
                timeout_sec=verify_timeout_sec,
            )
        else:
            res = _execute_scratch_trial_merge(
                runtime,
                spec,
                run,
                worktree_path,
                cur_target_sha,
                head_sha,
                verify_commands,
                verify_context=verify_ctx,
                timeout_sec=verify_timeout_sec,
                stop_event=stop_event,
            )
    except (WorkspaceError, OSError, ValueError) as exc:
        res = verify_infra_error(display_cmd, redact_text(str(exc)), elapsed_ms_since(trial_t0))
    step_duration_ms = res.duration_ms if res.duration_ms > 0 else elapsed_ms_since(trial_t0)
    post_forced_profile = runtime.get_forced_verify_profile(spec.id)
    pending_profile_intent = runtime.store.has_pending_control_intent(
        spec.id, (ControlIntentKind.SET_VERIFY_PROFILE,)
    )
    if post_forced_profile != pre_forced_profile or pending_profile_intent:
        stale_msg = (
            f"Stale trial-merge verification rejected for {spec.id}: verify profile escalated "
            f"in-flight ({pre_forced_profile or 'default'} -> {post_forced_profile or 'pending'})."
        )
        runtime.finish_step(
            step,
            StepStatus.FAILED,
            stale_msg,
            duration_ms=step_duration_ms,
            output_excerpt=_excerpt(res.combined_output),
            outcome_code=StepOutcomeCode.INTERRUPTED_RECOVERY.value,
            local_exit_code=res.exit_code,
            duration_measured=True,
        )
        run = runtime.store.update_run(
            run.model_copy(update={"verify_ms": run.verify_ms + res.duration_ms})
        )
        return run, False, stale_msg, None, None, None
    transient = extract_transient_verify_failure(res)
    timeout_reason = extract_verify_timeout_reason(res) if transient is None else None
    if res.succeeded:
        fail_log = ""
        summary = (
            f"Trial-merge verification passed against {spec.target_branch!r} ({cur_target_sha[:8]})"
        )
        trial_outcome = StepOutcomeCode.PASSED
    elif transient is not None:
        transient_tag = (
            f"transient verification infra failure "
            f"({transient.reason_code}, attempts={transient.attempts}/{transient.max_attempts})"
        )
        local_fail = _format_local_verify_failure(res)
        fail_log = f"[{transient_tag}]\n{local_fail}"
        summary = (
            f"Trial-merge verification failed against {spec.target_branch!r} "
            f"({cur_target_sha[:8]}) due to {transient_tag} (exit={res.exit_code})"
        )
        trial_outcome = StepOutcomeCode.VERIFY_TRANSIENT_INFRA
    elif timeout_reason is not None:
        timeout_tag = format_verify_timeout_tag(timeout_reason)
        local_fail = _format_local_verify_failure(res)
        fail_log = f"[{timeout_tag}]\n{local_fail}"
        summary = (
            f"Trial-merge verification timed out against {spec.target_branch!r} "
            f"({cur_target_sha[:8]}) due to {timeout_tag} "
            f"({timeout_reason}, exit={res.exit_code})"
        )
        trial_outcome = StepOutcomeCode.VERIFY_TIMEOUT
    else:
        fail_log = _format_local_verify_failure(res)
        summary = (
            f"Trial-merge verification failed against {spec.target_branch!r} "
            f"({cur_target_sha[:8]}, exit={res.exit_code})"
        )
        trial_outcome = StepOutcomeCode.VERIFY_FAILED
    runtime.finish_step(
        step,
        StepStatus.PASSED if res.succeeded else StepStatus.FAILED,
        summary,
        duration_ms=step_duration_ms,
        output_excerpt=_excerpt(fail_log if not res.succeeded else res.combined_output),
        outcome_code=trial_outcome.value,
        local_exit_code=res.exit_code,
        duration_measured=True,
    )
    run = runtime.store.update_run(
        run.model_copy(update={"verify_ms": run.verify_ms + res.duration_ms})
    )
    status_word = "passed" if res.succeeded else "failed"
    event_payload: dict[str, object] = {
        "target_branch": spec.target_branch,
        "target_sha": cur_target_sha,
        "passed": res.succeeded,
    }
    if transient is not None:
        event_payload["transient_reason_code"] = transient.reason_code
        event_payload["attempts"] = transient.attempts
        event_payload["max_attempts"] = transient.max_attempts
    if timeout_reason is not None:
        event_payload["timeout_reason"] = timeout_reason
    runtime.store.append_event(
        "run.merge_reverified",
        (
            f"Trial-merge verification {status_word} for {spec.id} "
            f"against {spec.target_branch!r} ({cur_target_sha[:8]})."
        ),
        spec_id=spec.id,
        run_id=run.id,
        payload=event_payload,
    )
    publish_failure = None
    if effective_head_sha:
        trial_status_detail = (
            f"Trial-merge verification passed ({display_cmd})"
            if res.succeeded
            else (
                f"Trial-merge verification infra failure ({transient.reason_code})"
                if transient is not None
                else (
                    f"Trial-merge verification timed out ({timeout_reason})"
                    if timeout_reason is not None
                    else f"Trial-merge verification failed (exit={res.exit_code})"
                )
            )
        )
        publish_status = partial(
            runtime.safe_publish_commit_status,
            effective_head_sha,
            "success" if res.succeeded else "failure",
            description=trial_status_detail,
            target_branch=spec.target_branch,
            target_sha=cur_target_sha,
            profile_name=verify_profile_name,
            spec_id=spec.id,
            run_id=run.id,
        )
        if res.succeeded:
            publish_status()
        else:
            # A failed status would block our own live PR check during locked disposition.
            publish_failure = publish_status
    return run, res.succeeded, fail_log, transient, timeout_reason, publish_failure


def run_trial_merge_verify(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    worktree_path: Path | None,
    cur_target_sha: str,
    head_sha: str | None,
    verify_cmd: str | Sequence[str],
    round_num: int,
    *,
    trial: MergeTrial | None = None,
    stop_event: threading.Event | None = None,
) -> tuple[RunRecord, bool, str, TransientVerifyFailure | None]:
    run, passed, fail_log, transient, _timeout_reason, publish_failure = (
        _run_trial_merge_verify_with_timeout(
            runtime,
            spec,
            run,
            worktree_path,
            cur_target_sha,
            head_sha,
            verify_cmd,
            round_num,
            trial=trial,
            stop_event=stop_event,
        )
    )
    if publish_failure is not None:
        publish_failure()
    return run, passed, fail_log, transient


@dataclass(frozen=True)
class TrialMergeKey:
    """Canonical identity of an audited trial-merge verification target."""

    target_sha: str
    head_sha: str | None
    forced_verify_profile: str | None
    spec_sha: str
    trial_tree_oid: str | None
    envelope_digest: str | None


@dataclass(frozen=True)
class DeferredTrialMerge:
    """Pinned trial-merge verification inputs deferred outside the per-branch lock."""

    key: TrialMergeKey
    trial: MergeTrial | None


@dataclass(frozen=True)
class DeferredTrialOutcome:
    """Result of executing deferred trial-merge verification outside the branch lock."""

    run: RunRecord
    launched: bool = False
    cancelled: bool = False
    control_changed: bool = False
    verified_key: TrialMergeKey | None = None
    publish_failure: Callable[[], bool] | None = None
    trial: MergeTrial | None = None
    pending_verify_profile: bool = False
    in_lock_pr_error: str | None = None
    verify_failure: str | None = None
    verify_transient: TransientVerifyFailure | None = None
    verify_timeout_reason: Literal["idle", "ceiling"] | None = None


@dataclass(frozen=True)
class FailedTrialDisposition:
    """In-lock adjudication of a failed out-of-lock trial-merge verification."""

    run: RunRecord
    already_merged_pr: PullRequestInfo | None = None
    paused_run: RunRecord | None = None
    pause_reason: str | None = None
    retry_stale: bool = False
    verify_failure: str | None = None
    verify_transient: TransientVerifyFailure | None = None
    verify_timeout_reason: Literal["idle", "ceiling"] | None = None


@dataclass(frozen=True)
class LockedMergeStepResult:
    """Outcome of final in-lock pre-merge checks and `execute_merge_step_in_lock`."""

    run: RunRecord
    already_merged_pr: PullRequestInfo | None = None
    paused_run: RunRecord | None = None
    pause_reason: str | None = None
    merged_run: RunRecord | None = None
    merged_summary: str = ""
    merge_err: str | None = None


@dataclass(frozen=True)
class BranchFreshnessResult:
    """Outcome of sampling target-branch drift inside `MergeQueue`'s branch lock."""

    run: RunRecord
    cur_target_sha: str
    already_merged_pr: PullRequestInfo | None = None
    in_lock_pr: PullRequestInfo | None = None
    in_lock_pr_error: str | None = None
    regated_run: RunRecord | None = None
    trial: MergeTrial | None = None
    trial_verify_ran: bool = False
    conflict_info: MergeConflictInfo | None = None
    conflict_err: str | None = None
    verify_failure: str | None = None
    verify_transient: TransientVerifyFailure | None = None
    held: bool = False
    pending_verify_profile: bool = False
    verify_timeout_reason: Literal["idle", "ceiling"] | None = None
    deferred_trial_verify: DeferredTrialMerge | None = None


def _sync_target_branch_in_lock(runtime: EngineRuntime, target_branch: str) -> None:
    if not isinstance(runtime.host, LocalGitAdapter) or runtime.handoff_enabled():
        runtime.fetch_target_origin()
    if isinstance(runtime.host, LocalGitAdapter) and runtime.handoff_enabled():
        runtime.sync_local_target_branch_from_origin(target_branch)


def _build_trial_merge_key(
    runtime: EngineRuntime,
    *,
    spec_id: str,
    cur_target_sha: str,
    pinned_head_sha: str | None,
    trial: MergeTrial | None,
) -> TrialMergeKey:
    trial_tree_oid: str | None = None
    envelope_digest: str | None = None
    if trial is not None:
        trial_tree_oid = runtime.run_target_git(
            ["rev-parse", f"{trial.checkout_sha}^{{tree}}"], check=True
        ).stdout.strip()
        envelope_digest = trial.envelope_digest
    return TrialMergeKey(
        target_sha=cur_target_sha,
        head_sha=pinned_head_sha,
        forced_verify_profile=runtime.get_forced_verify_profile(spec_id),
        spec_sha=compute_spec_sha(runtime.spec_store.get_spec(spec_id)),
        trial_tree_oid=trial_tree_oid,
        envelope_digest=envelope_digest,
    )


def evaluate_branch_freshness_in_lock(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord,
    pr_number: int,
    base_sha: str | None,
    pinned_head_sha: str | None,
    active_wt: Path | None,
    verify_cmd: str,
    step_round: int,
    stop_event: threading.Event | None = None,
    defer_trial_merge_verify: bool = False,
    verified_trial_key: TrialMergeKey | None = None,
) -> BranchFreshnessResult:
    """Check in-lock PR state, target drift, mergeability, and optional trial-merge verify."""
    from forgecruise.config import MergeFreshnessPolicy

    _sync_target_branch_in_lock(runtime, spec.target_branch)

    in_lock_pr = runtime.safe_get_pull_request(
        branch_name=run.branch_name,
        pr_number=pr_number,
        spec_id=spec.id,
        run_id=run.id,
    )
    if (
        in_lock_pr is not None
        and in_lock_pr.number == pr_number
        and in_lock_pr.state == PullRequestState.MERGED
    ):
        return BranchFreshnessResult(
            run=run,
            cur_target_sha="",
            already_merged_pr=in_lock_pr,
            in_lock_pr=in_lock_pr,
        )

    if pr_err := validate_in_lock_pr_before_drift(runtime, spec, run, pr_number, in_lock_pr):
        return BranchFreshnessResult(
            run=run,
            cur_target_sha="",
            in_lock_pr=in_lock_pr,
            in_lock_pr_error=pr_err,
        )
    assert in_lock_pr is not None

    if runtime.store.get_spec_controls(spec.id).held or runtime.store.has_pending_control_intent(
        spec.id, (ControlIntentKind.HOLD,)
    ):
        return BranchFreshnessResult(
            run=run,
            cur_target_sha="",
            in_lock_pr=in_lock_pr,
            held=True,
        )
    if runtime.store.has_pending_control_intent(spec.id, (ControlIntentKind.SET_VERIFY_PROFILE,)):
        return BranchFreshnessResult(
            run=run,
            cur_target_sha="",
            in_lock_pr=in_lock_pr,
            pending_verify_profile=True,
        )

    cur_target_sha = runtime.resolve_target_branch_sha(spec.target_branch)
    trial = (
        runtime.audit_promotion(spec, run, cur_target_sha, stop_event=stop_event)
        if spec.is_promotion
        else None
    )
    if isinstance(trial, RunRecord):
        return BranchFreshnessResult(
            run=trial,
            cur_target_sha=cur_target_sha,
            in_lock_pr=in_lock_pr,
            regated_run=trial,
        )
    if isinstance(trial, MergeConflictInfo):
        return BranchFreshnessResult(
            run=run,
            cur_target_sha=cur_target_sha,
            in_lock_pr=in_lock_pr,
            conflict_info=trial,
        )
    target_unchanged = is_target_unchanged(
        runtime, base_sha or run.base_sha, cur_target_sha, run.branch_name, pinned_head_sha
    )
    if (
        target_unchanged
        and in_lock_pr.mergeable
        and (spec.is_promotion or cur_target_sha == run.base_sha)
    ):
        if (
            not spec.is_promotion
            and pinned_head_sha
            and runtime.resolve_merge_strategy(spec) == MergeStrategy.REBASE
        ):
            try:
                expected_tree = runtime.run_target_git(
                    ["rev-parse", f"{pinned_head_sha}^{{tree}}"], check=True
                ).stdout.strip()
                runtime._verify_promotion_rebase_replay_tree(
                    cur_target_sha, pinned_head_sha, expected_tree
                )
            except (WorkspaceError, OSError, ValueError) as exc:
                return BranchFreshnessResult(
                    run=run,
                    cur_target_sha=cur_target_sha,
                    in_lock_pr=in_lock_pr,
                    in_lock_pr_error=f"Cannot audit rebase replay tree: {exc}",
                )
        return BranchFreshnessResult(
            run=run,
            trial=trial,
            cur_target_sha=cur_target_sha,
            in_lock_pr=in_lock_pr,
        )

    mergeable, conflicts, check_err = check_freshness_mergeability(
        runtime, run.branch_name, spec.target_branch, cur_target_sha, pinned_head_sha
    )
    if check_err is not None:
        return BranchFreshnessResult(
            run=run,
            cur_target_sha=cur_target_sha,
            in_lock_pr=in_lock_pr,
            conflict_err=(
                f"Failed to check mergeability for {spec.id} against updated "
                f"{spec.target_branch!r}: {check_err}"
            ),
        )
    if not mergeable:
        files = ", ".join(conflicts) if conflicts else "(unresolved conflicts)"
        return BranchFreshnessResult(
            run=run,
            cur_target_sha=cur_target_sha,
            in_lock_pr=in_lock_pr,
            conflict_info=MergeConflictInfo(
                target_branch=spec.target_branch,
                target_sha=cur_target_sha,
                head_sha=pinned_head_sha or "",
                conflict_files=tuple(conflicts),
                reason=(
                    f"Target branch {spec.target_branch!r} advanced with Git merge "
                    f"conflicts for {spec.id} in: {files}"
                ),
            ),
        )
    if not spec.is_promotion and in_lock_pr.mergeable and cur_target_sha != run.base_sha:
        current = runtime.spec_store.get_spec(spec.id)
        trial = runtime.audit_merge_tree(
            current,
            run,
            cur_target_sha,
            compute_spec_sha(current),
            run.boundary_check or PathBoundaryCheck(passed=True),
        )
        if isinstance(trial, RunRecord):
            return BranchFreshnessResult(
                run=trial,
                cur_target_sha=cur_target_sha,
                in_lock_pr=in_lock_pr,
                regated_run=trial,
            )
        if isinstance(trial, MergeConflictInfo):
            return BranchFreshnessResult(
                run=run,
                cur_target_sha=cur_target_sha,
                in_lock_pr=in_lock_pr,
                conflict_info=trial,
            )
    if target_unchanged or not in_lock_pr.mergeable:
        # Local merge-tree is clean; skip trial-merge verify and let pre_merge_error
        # enforce the host mergeability gate.
        return BranchFreshnessResult(
            run=run,
            cur_target_sha=cur_target_sha,
            in_lock_pr=in_lock_pr,
            trial=trial,
        )
    if runtime.config.merge_freshness_policy == MergeFreshnessPolicy.TRIAL_MERGE_VERIFY:
        if reason := runtime.approval_error(spec, run):
            pending = reason == PENDING_VERIFY_PROFILE_ERROR
            return BranchFreshnessResult(
                run=run,
                cur_target_sha=cur_target_sha,
                in_lock_pr=in_lock_pr,
                trial=trial,
                pending_verify_profile=pending,
                in_lock_pr_error=None if pending else reason,
            )
        try:
            current_key = _build_trial_merge_key(
                runtime,
                spec_id=spec.id,
                cur_target_sha=cur_target_sha,
                pinned_head_sha=pinned_head_sha,
                trial=trial,
            )
        except (WorkspaceError, OSError, ValueError, subprocess.CalledProcessError) as exc:
            return BranchFreshnessResult(
                run=run,
                cur_target_sha=cur_target_sha,
                in_lock_pr=in_lock_pr,
                trial=trial,
                in_lock_pr_error=f"Cannot audit trial-merge tree: {exc}",
            )
        if (
            verified_trial_key is not None
            and verified_trial_key == current_key
            and (
                not spec.is_promotion
                or (
                    trial is not None
                    and verified_trial_key.envelope_digest is not None
                    and runtime.promotion_envelope_matches(run, trial)
                )
            )
        ):
            return BranchFreshnessResult(
                run=run,
                cur_target_sha=cur_target_sha,
                in_lock_pr=in_lock_pr,
                trial=trial,
                trial_verify_ran=True,
            )
        if defer_trial_merge_verify:
            return BranchFreshnessResult(
                run=run,
                cur_target_sha=cur_target_sha,
                in_lock_pr=in_lock_pr,
                trial=trial,
                deferred_trial_verify=DeferredTrialMerge(key=current_key, trial=trial),
            )
        pre_trial_forced = runtime.get_forced_verify_profile(spec.id)
        try:
            run, passed, trial_fail, trial_transient, trial_timeout_reason, publish_failure = (
                _run_trial_merge_verify_with_timeout(
                    runtime,
                    spec,
                    run,
                    active_wt,
                    cur_target_sha,
                    pinned_head_sha,
                    verify_cmd,
                    step_round,
                    trial=trial,
                    stop_event=stop_event,
                )
            )
        except VerifyProfileError as exc:
            return BranchFreshnessResult(
                run=run,
                cur_target_sha=cur_target_sha,
                in_lock_pr=in_lock_pr,
                trial=trial,
                in_lock_pr_error=str(exc),
            )
        if not passed:
            if publish_failure is not None:
                publish_failure()
            post_trial_forced = runtime.get_forced_verify_profile(spec.id)
            pending_after_trial = runtime.store.has_pending_control_intent(
                spec.id, (ControlIntentKind.SET_VERIFY_PROFILE,)
            )
            if pending_after_trial:
                return BranchFreshnessResult(
                    run=run,
                    cur_target_sha=cur_target_sha,
                    in_lock_pr=in_lock_pr,
                    trial=trial,
                    trial_verify_ran=True,
                    pending_verify_profile=True,
                )
            if post_trial_forced != pre_trial_forced:
                return BranchFreshnessResult(
                    run=run,
                    cur_target_sha=cur_target_sha,
                    in_lock_pr=in_lock_pr,
                    trial=trial,
                    trial_verify_ran=True,
                    in_lock_pr_error=trial_fail,
                )
            return BranchFreshnessResult(
                run=run,
                cur_target_sha=cur_target_sha,
                in_lock_pr=in_lock_pr,
                trial=trial,
                trial_verify_ran=True,
                verify_failure=trial_fail,
                verify_transient=trial_transient,
                verify_timeout_reason=trial_timeout_reason,
            )
        return BranchFreshnessResult(
            run=run,
            cur_target_sha=cur_target_sha,
            in_lock_pr=in_lock_pr,
            trial=trial,
            trial_verify_ran=True,
        )
    return BranchFreshnessResult(
        run=run,
        cur_target_sha=cur_target_sha,
        in_lock_pr=in_lock_pr,
        trial=trial,
    )


def run_deferred_trial_merge_verify(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord,
    deferred: DeferredTrialMerge,
    active_wt: Path | None,
    verify_cmd: str,
    step_round: int,
    stop_event: threading.Event | None = None,
) -> DeferredTrialOutcome:
    """Execute pinned trial-merge verification outside `merge_branch(spec.target_branch)`."""
    if stop_event is not None and stop_event.is_set():
        return DeferredTrialOutcome(run=run, launched=False, cancelled=True, trial=deferred.trial)

    pre_trial_forced = runtime.get_forced_verify_profile(spec.id)
    if (
        pre_trial_forced != deferred.key.forced_verify_profile
        or runtime.store.get_spec_controls(spec.id).held
        or runtime.store.has_pending_control_intent(
            spec.id, (ControlIntentKind.HOLD, ControlIntentKind.SET_VERIFY_PROFILE)
        )
    ):
        return DeferredTrialOutcome(
            run=run, launched=False, control_changed=True, trial=deferred.trial
        )

    try:
        updated_run, passed, trial_fail, trial_transient, trial_timeout_reason, publish_failure = (
            _run_trial_merge_verify_with_timeout(
                runtime,
                spec,
                run,
                active_wt,
                deferred.key.target_sha,
                deferred.key.head_sha,
                verify_cmd,
                step_round,
                trial=deferred.trial,
                stop_event=stop_event,
            )
        )
    except VerifyProfileError as exc:
        return DeferredTrialOutcome(
            run=run,
            launched=True,
            trial=deferred.trial,
            in_lock_pr_error=str(exc),
        )

    if stop_event is not None and stop_event.is_set():
        return DeferredTrialOutcome(
            run=updated_run,
            launched=True,
            cancelled=True,
            trial=deferred.trial,
        )

    if passed:
        return DeferredTrialOutcome(
            run=updated_run,
            launched=True,
            verified_key=deferred.key,
            trial=deferred.trial,
        )

    post_trial_forced = runtime.get_forced_verify_profile(spec.id)
    pending_after_trial = runtime.store.has_pending_control_intent(
        spec.id, (ControlIntentKind.SET_VERIFY_PROFILE,)
    )
    if pending_after_trial:
        return DeferredTrialOutcome(
            run=updated_run,
            launched=True,
            trial=deferred.trial,
            pending_verify_profile=True,
        )
    if post_trial_forced != pre_trial_forced:
        return DeferredTrialOutcome(
            run=updated_run,
            launched=True,
            trial=deferred.trial,
            in_lock_pr_error=trial_fail,
        )
    return DeferredTrialOutcome(
        run=updated_run,
        launched=True,
        trial=deferred.trial,
        publish_failure=publish_failure,
        verify_failure=trial_fail,
        verify_transient=trial_transient,
        verify_timeout_reason=trial_timeout_reason,
    )


def adjudicate_deferred_trial_failure_in_lock(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord,
    pr_number: int,
    deferred: DeferredTrialMerge,
    outcome: DeferredTrialOutcome,
    handoff_stage: HandoffStage,
    stop_event: threading.Event | None = None,
) -> FailedTrialDisposition:
    """Re-enter the branch lock briefly to adjudicate a failed unlocked trial-merge verify."""
    _sync_target_branch_in_lock(runtime, spec.target_branch)
    if stop_event is not None and stop_event.is_set():
        return FailedTrialDisposition(run=run, pause_reason="Landing cancelled")

    in_lock_pr = runtime.safe_get_pull_request(
        branch_name=run.branch_name,
        pr_number=pr_number,
        spec_id=spec.id,
        run_id=run.id,
    )
    if (
        in_lock_pr is not None
        and in_lock_pr.number == pr_number
        and in_lock_pr.state == PullRequestState.MERGED
    ):
        return FailedTrialDisposition(run=run, already_merged_pr=in_lock_pr)

    if pr_err := validate_in_lock_pr_before_drift(runtime, spec, run, pr_number, in_lock_pr):
        return FailedTrialDisposition(run=run, pause_reason=pr_err)

    if paused := pause_run_for_control_gate(
        runtime,
        spec,
        run,
        handoff_stage=handoff_stage,
        force_profile=outcome.pending_verify_profile,
    ):
        return FailedTrialDisposition(run=paused, paused_run=paused)

    if outcome.in_lock_pr_error is not None:
        return FailedTrialDisposition(run=run, pause_reason=outcome.in_lock_pr_error)

    live_forced = runtime.get_forced_verify_profile(spec.id)
    if live_forced != deferred.key.forced_verify_profile:
        prev_prof = deferred.key.forced_verify_profile or "default"
        return FailedTrialDisposition(
            run=run,
            pause_reason=(
                f"Stale trial-merge verification rejected for {spec.id}: verify profile escalated "
                f"({prev_prof} -> {live_forced or 'default'})."
            ),
        )

    if paused := pause_on_landing_approval_error(runtime, spec, run, handoff_stage=handoff_stage):
        return FailedTrialDisposition(run=paused, paused_run=paused)

    if stop_event is not None and stop_event.is_set():
        return FailedTrialDisposition(run=run, pause_reason="Landing cancelled")

    locked_target_sha = runtime.resolve_target_branch_sha(spec.target_branch)
    locked_spec_sha = compute_spec_sha(runtime.spec_store.get_spec(spec.id))
    is_ordinary_failure = (
        outcome.verify_transient is None
        and outcome.verify_timeout_reason is None
        and outcome.in_lock_pr_error is None
        and not outcome.pending_verify_profile
    )
    if is_ordinary_failure and (
        locked_target_sha != deferred.key.target_sha or locked_spec_sha != deferred.key.spec_sha
    ):
        return FailedTrialDisposition(run=run, retry_stale=True)

    return FailedTrialDisposition(
        run=run,
        verify_failure=outcome.verify_failure,
        verify_transient=outcome.verify_transient,
        verify_timeout_reason=outcome.verify_timeout_reason,
    )


def finalize_ready_merge_in_lock(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord,
    fresh: BranchFreshnessResult,
    pr_number: int,
    step_round: int,
    handoff_stage: HandoffStage,
    cleanup_worktrees: Any,
    stop_event: threading.Event | None = None,
) -> LockedMergeStepResult:
    """Run final pre-merge checks, reserve `MERGING`, and execute the merge inside the lock."""
    cur_target_sha = fresh.cur_target_sha
    final_pr = (
        runtime.safe_get_pull_request(
            branch_name=run.branch_name,
            pr_number=pr_number,
            spec_id=spec.id,
            run_id=run.id,
        )
        if fresh.trial_verify_ran
        else fresh.in_lock_pr
    )
    if (
        final_pr is not None
        and final_pr.number == pr_number
        and final_pr.state == PullRequestState.MERGED
    ):
        return LockedMergeStepResult(run=run, already_merged_pr=final_pr)
    if reason := pre_merge_error(runtime, spec, run, pr_number, final_pr):
        return LockedMergeStepResult(run=run, pause_reason=reason)
    if paused := pause_on_landing_approval_error(runtime, spec, run, handoff_stage=handoff_stage):
        return LockedMergeStepResult(run=paused, paused_run=paused)
    if not isinstance(runtime.host, LocalGitAdapter) or runtime.handoff_enabled():
        try:
            runtime.git_ops.verify_remote_target(spec.target_branch, cur_target_sha)
        except WorkspaceError as exc:
            return LockedMergeStepResult(run=run, pause_reason=str(exc))
    if runtime.resolve_target_branch_sha(spec.target_branch) != cur_target_sha:
        return LockedMergeStepResult(
            run=run, pause_reason="Target changed during merge verification, retry required"
        )
    if stop_event is not None and stop_event.is_set():
        return LockedMergeStepResult(run=run, pause_reason="Landing cancelled")
    if spec.is_promotion and (
        fresh.trial is None or not runtime.promotion_envelope_matches(run, fresh.trial)
    ):
        return LockedMergeStepResult(
            run=run,
            pause_reason=(
                "Promotion member envelope changed during verification. Retry to re-audit."
            ),
        )
    strategy = runtime.resolve_merge_strategy(spec)
    if error := runtime.merge_strategy_error(strategy):
        return LockedMergeStepResult(run=run, pause_reason=error)
    reserved = reserve_merge_or_pause(
        runtime, spec, run, handoff_stage=handoff_stage, stop_event=stop_event
    )
    if reserved is None:
        return LockedMergeStepResult(run=run, pause_reason="Landing cancelled")
    run = reserved
    if run.phase != RunPhase.MERGING:
        return LockedMergeStepResult(run=run, paused_run=run)
    merged_run, merged_summary, merge_err, cancelled_in_merge = execute_merge_step_in_lock(
        runtime,
        spec=spec,
        run=run,
        pr_number=pr_number,
        step_round=step_round,
        cur_target_sha=cur_target_sha,
        strategy=strategy,
        cleanup_worktrees=cleanup_worktrees,
        stop_event=stop_event,
    )
    if cancelled_in_merge:
        return LockedMergeStepResult(run=run, pause_reason="Landing cancelled")
    return LockedMergeStepResult(
        run=run,
        merged_run=merged_run,
        merged_summary=merged_summary,
        merge_err=merge_err,
    )


def check_landing_spec_prerequisites(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    by_id: dict[str, SpecContract],
    *,
    handoff_stage: HandoffStage,
) -> RunRecord | None:
    """Block landing on SPIKE specs, branch policy errors, unmet depends_on, or merge_after."""
    from forgecruise.engine._helpers import (
        check_merge_after_prerequisites,
        format_merge_after_hold_reason,
        format_spike_pause,
    )
    from forgecruise.models import SpecKind, SpecStatus

    if spec.kind == SpecKind.SPIKE:
        spike_reason, spike_cli = format_spike_pause(spec.id, runtime.cli_flag)
        return pause_awaiting_pr_approval(
            runtime,
            spec,
            run,
            spike_reason,
            suggested_cli=spike_cli,
            handoff_stage=handoff_stage,
            extra_payload={"reason_code": "spike_non_mergeable"},
        )
    if policy_err := runtime.branch_policy_error(spec):
        return runtime.pause_cb(spec, run, policy_err, handoff_stage=handoff_stage)
    if not isinstance(runtime.host, LocalGitAdapter) or runtime.has_target_origin():
        runtime.fetch_target_origin()
    unmet = [
        dep for dep in spec.depends_on if dep not in by_id or by_id[dep].status != SpecStatus.MERGED
    ]
    if unmet:
        return pause_awaiting_pr_approval(
            runtime,
            spec,
            run,
            f"Refusing to merge {spec.id}: unmet dependencies ({', '.join(unmet)}).",
            suggested_cli=f"forgecruise run once --spec {spec.id}{runtime.cli_flag}",
            handoff_stage=handoff_stage,
        )
    closed_ma, pending_ma = check_merge_after_prerequisites(spec, by_id)
    if closed_ma or pending_ma:
        ma_reason, ma_payload = format_merge_after_hold_reason(spec.id, closed_ma, pending_ma)
        return pause_awaiting_pr_approval(
            runtime,
            spec,
            run,
            ma_reason,
            suggested_cli=f"forgecruise run once --spec {spec.id}{runtime.cli_flag}",
            handoff_stage=handoff_stage,
            extra_payload=ma_payload,
        )
    return None


def cleanup_active_worktrees(runtime: EngineRuntime, spec_id: str, active_wt: Path | None) -> None:
    """Clean up active and canonical worktrees registered for `spec_id`."""
    checker = getattr(runtime.sandbox, "is_registered_worktree", None)
    if active_wt is not None and (not callable(checker) or checker(active_wt)):
        runtime.sandbox.cleanup_worktree(active_wt)
    canonical = runtime.sandbox.worktree_path_for(spec_id)
    if (
        canonical != active_wt
        and canonical.exists()
        and (not callable(checker) or checker(canonical))
    ):
        runtime.sandbox.cleanup_worktree(canonical)


def pause_awaiting_pr_approval(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    message: str,
    *,
    suggested_cli: str,
    handoff_stage: HandoffStage,
    extra_payload: dict[str, object] | None = None,
) -> RunRecord:
    """Pause (or idempotently update reason/CLI) at `AWAITING_PR_APPROVAL`."""
    if (
        run.phase == RunPhase.NEEDS_HUMAN
        and run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    ):
        if run.status_reason == message and run.suggested_cli == suggested_cli:
            return run
        return runtime.store.update_run(
            run.model_copy(update={"status_reason": message, "suggested_cli": suggested_cli})
        )
    return runtime.pause_needs_human(
        spec=spec,
        run=run,
        gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
        reason=message,
        suggested_cli=suggested_cli,
        handoff_stage=handoff_stage,
        extra_event_payload=extra_payload,
    )


def pause_if_pr_not_ready_for_landing(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    live_pr: PullRequestInfo,
    *,
    handoff_stage: HandoffStage,
) -> RunRecord | None:
    """Return a paused/unchanged run when PR head_sha, approval, or checks are not ready."""
    head_sha_lagging = bool(live_pr.head_sha and run.head_sha and live_pr.head_sha != run.head_sha)
    stale_spike_approval = runtime.has_stale_spike_approval(spec, run, live_pr)
    if (
        not head_sha_lagging
        and not stale_spike_approval
        and is_pr_checks_and_approval_ready(runtime, spec.target_branch, live_pr)
    ):
        return None
    if not run.phase.is_transient:
        return run
    needs_approval = runtime.requires_human_approval(spec.target_branch)
    if head_sha_lagging:
        reason = (
            f"Waiting for host PR #{live_pr.number} head_sha to catch up "
            f"and CI checks to settle on {spec.target_branch!r}."
        )
    elif stale_spike_approval:
        reason = (
            f"Prior SPIKE PR #{live_pr.number} approval was invalidated on "
            f"conversion; fresh human PR approval required on {spec.target_branch!r}."
        )
    elif needs_approval and not live_pr.approved:
        reason = (
            f"All checks and review passed; awaiting human PR approval on "
            f"{spec.target_branch!r} (PR #{live_pr.number})."
        )
    else:
        reason = (
            f"Waiting for PR #{live_pr.number} readiness on "
            f"{spec.target_branch!r} (checks={live_pr.checks_status.value})."
        )
    cli = (
        f"forgecruise pr approve {spec.id}{runtime.cli_flag}"
        if needs_approval and not head_sha_lagging
        else f"forgecruise run once --spec {spec.id}{runtime.cli_flag}"
    )
    return runtime.pause_needs_human(
        spec=spec,
        run=run,
        gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
        reason=reason,
        suggested_cli=cli,
        handoff_stage=handoff_stage,
    )


def pause_run_if_spec_held(
    runtime: EngineRuntime,
    spec: SpecContract,
    current_run: RunRecord,
    *,
    handoff_stage: HandoffStage,
    force: bool = False,
) -> RunRecord | None:
    """Pause `current_run` at `AWAITING_PR_APPROVAL` (`spec_held`) if held or HOLD pending."""
    controls = runtime.store.get_spec_controls(spec.id)
    pending_hold = runtime.store.has_pending_control_intent(spec.id, (ControlIntentKind.HOLD,))
    if not controls.held and not pending_hold and not force:
        return None
    if controls.held:
        raw_reason = redact_text((controls.hold_reason or "").strip()) or "operator hold active"
        actor_part = (
            f" (by {redact_text(controls.held_by)})"
            if controls.held_by and controls.held_by.strip()
            else ""
        )
        hold_msg = f"spec_held: Landing paused for {spec.id}{actor_part}: {raw_reason}"
    else:
        hold_msg = f"spec_held: Landing paused for {spec.id} due to pending hold intent."
    unhold_cli = f"forgecruise run unhold {spec.id}{runtime.cli_flag}"
    hold_payload: dict[str, object] = {
        "reason_code": "spec_held",
        "hold_reason": redact_text(controls.hold_reason) if controls.hold_reason else None,
        "held_by": redact_text(controls.held_by) if controls.held_by else None,
        "pending_hold_intent": pending_hold,
    }
    if (
        current_run.phase == RunPhase.NEEDS_HUMAN
        and current_run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        and current_run.status_reason == hold_msg
        and current_run.suggested_cli == unhold_cli
    ):
        return current_run
    return runtime.pause_needs_human(
        spec=spec,
        run=current_run,
        gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
        reason=hold_msg,
        suggested_cli=unhold_cli,
        handoff_stage=handoff_stage,
        extra_event_payload=hold_payload,
    )


def pause_run_if_pending_verify_profile(
    runtime: EngineRuntime,
    spec: SpecContract,
    current_run: RunRecord,
    *,
    handoff_stage: HandoffStage,
    force: bool = False,
) -> RunRecord | None:
    """Pause `current_run` at `AWAITING_PR_APPROVAL` if a `SET_VERIFY_PROFILE` intent is pending."""
    pending = runtime.store.has_pending_control_intent(
        spec.id, (ControlIntentKind.SET_VERIFY_PROFILE,)
    )
    if not pending and not force:
        return None
    msg = (
        f"verify_profile_escalation_pending: Landing paused for {spec.id} due to pending "
        "set_verify_profile intent."
    )
    cli = f"forgecruise run once --spec {spec.id}{runtime.cli_flag}"
    payload: dict[str, object] = {
        "reason_code": "verify_profile_escalation_pending",
        "pending_verify_profile_intent": pending,
    }
    if (
        current_run.phase == RunPhase.NEEDS_HUMAN
        and current_run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        and current_run.status_reason == msg
        and current_run.suggested_cli == cli
    ):
        return current_run
    return runtime.pause_needs_human(
        spec=spec,
        run=current_run,
        gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
        reason=msg,
        suggested_cli=cli,
        handoff_stage=handoff_stage,
        extra_event_payload=payload,
    )


def pause_run_for_control_gate(
    runtime: EngineRuntime,
    spec: SpecContract,
    current_run: RunRecord,
    *,
    handoff_stage: HandoffStage,
    force_hold: bool = False,
    force_profile: bool = False,
) -> RunRecord | None:
    """Pause at `AWAITING_PR_APPROVAL` if held, pending `HOLD`, or pending `SET_VERIFY_PROFILE`."""
    if paused := pause_run_if_spec_held(
        runtime, spec, current_run, handoff_stage=handoff_stage, force=force_hold
    ):
        return paused
    return pause_run_if_pending_verify_profile(
        runtime, spec, current_run, handoff_stage=handoff_stage, force=force_profile
    )


def pause_on_landing_approval_error(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    *,
    handoff_stage: HandoffStage,
) -> RunRecord | None:
    reason = runtime.approval_error(spec, run)
    if reason == PENDING_VERIFY_PROFILE_ERROR:
        # Honor the observed intent even if it drains before the pause is recorded.
        return pause_run_if_pending_verify_profile(
            runtime, spec, run, handoff_stage=handoff_stage, force=True
        )
    if reason:
        return runtime.pause_cb(spec, run, reason, handoff_stage=handoff_stage)
    return None


def reserve_merge_or_pause(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    *,
    handoff_stage: HandoffStage,
    stop_event: threading.Event | None = None,
) -> RunRecord | None:
    """Pin the profile and recheck controls before reservation. None signals cancellation."""
    expected_profile = runtime.get_forced_verify_profile(spec.id)
    if paused := pause_run_for_control_gate(runtime, spec, run, handoff_stage=handoff_stage):
        return paused
    if paused := pause_on_landing_approval_error(runtime, spec, run, handoff_stage=handoff_stage):
        return paused
    if stop_event is not None and stop_event.is_set():
        return None
    reserved = runtime.store.reserve_merge(run, expected_profile=expected_profile)
    if reserved is not None:
        runtime.record_phase_change(reserved)
        return reserved
    if paused := pause_run_for_control_gate(runtime, spec, run, handoff_stage=handoff_stage):
        return paused
    return runtime.pause_needs_human(
        spec=spec,
        run=run,
        gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
        reason="Landing controls changed. Re-verification required.",
        suggested_cli=f"forgecruise run once --spec {spec.id}{runtime.cli_flag}",
        handoff_stage=handoff_stage,
    )


def resolve_in_lock_control_gate(
    runtime: EngineRuntime,
    *,
    fresh: BranchFreshnessResult,
    spec: SpecContract,
    handoff_stage: HandoffStage,
    reevaluate: Any,
) -> tuple[BranchFreshnessResult, RunRecord | None]:
    """Handle `held`/`pending_verify_profile` short-circuit, re-evaluating once if cleared."""
    if fresh.regated_run is not None or fresh.in_lock_pr_error is not None:
        return fresh, None
    if not (fresh.held or fresh.pending_verify_profile):
        return fresh, pause_run_for_control_gate(
            runtime, spec, fresh.run, handoff_stage=handoff_stage
        )
    if gated_run := pause_run_for_control_gate(
        runtime, spec, fresh.run, handoff_stage=handoff_stage
    ):
        return fresh, gated_run
    fresh = reevaluate()
    if fresh.already_merged_pr is not None:
        return fresh, None
    if fresh.held or fresh.pending_verify_profile:
        paused_gate = pause_run_for_control_gate(
            runtime,
            spec,
            fresh.run,
            handoff_stage=handoff_stage,
            force_hold=fresh.held,
            force_profile=fresh.pending_verify_profile,
        )
        return fresh, paused_gate or fresh.run
    return fresh, None


def format_trial_merge_pause_reason(
    target_branch: str,
    verify_cmd: str,
    transient: TransientVerifyFailure | None,
    *,
    timeout_reason: Literal["idle", "ceiling"] | None = None,
) -> str:
    """Build a safe human pause reason for a trial-merge verification failure."""
    if transient is not None:
        return (
            f"Trial-merge verification paused against updated {target_branch!r} "
            f"due to transient verification infra failure "
            f"({transient.reason_code}, attempts={transient.attempts}/{transient.max_attempts}; "
            f"{verify_cmd}); Auto-Fix skipped."
        )
    if timeout_reason is not None:
        timeout_tag = format_verify_timeout_tag(timeout_reason)
        return (
            f"Trial-merge verification paused against updated {target_branch!r} "
            f"due to {timeout_tag} ({timeout_reason}; {verify_cmd}); Auto-Fix skipped."
        )
    return f"Trial-merge verification failed against updated {target_branch!r} ({verify_cmd})."


def execute_merge_step_in_lock(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord,
    pr_number: int,
    step_round: int,
    cur_target_sha: str,
    strategy: MergeStrategy,
    cleanup_worktrees: Any,
    stop_event: threading.Event | None = None,
) -> tuple[RunRecord | None, str, str | None, bool]:
    """Execute host PR merge + optional origin push while recording measured `StepKind.MERGE`."""
    if error := runtime.merge_strategy_error(strategy):
        return None, "", error, False
    merge_step = runtime.record_step(
        run.id,
        step_round,
        StepKind.MERGE,
        StepStatus.RUNNING,
        f"Merging ({strategy.value}) PR #{pr_number} into {spec.target_branch}",
        finished=False,
        duration_measured=False,
    )
    merge_t0 = time.monotonic()

    def _end_merge(
        status: StepStatus,
        msg: str,
        code: StepOutcomeCode,
        *,
        excerpt: str = "",
    ) -> None:
        runtime.finish_step(
            merge_step,
            status,
            msg,
            duration_ms=elapsed_ms_since(merge_t0),
            output_excerpt=_excerpt(excerpt) if excerpt else None,
            outcome_code=code.value,
            duration_measured=True,
        )

    if stop_event is not None and stop_event.is_set():
        _end_merge(StepStatus.FAILED, "Landing cancelled", StepOutcomeCode.MERGE_CANCELLED)
        return None, "", "Landing cancelled", True
    cleanup_worktrees()
    merge_sha: str | None = None
    merge_err: str | None = None
    try:
        merge = runtime.host.merge_pull_request
        options: dict[str, Any] = {}
        params = inspect.signature(merge).parameters
        if "expected_head_sha" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            options["expected_head_sha"] = run.head_sha
        if spec.is_promotion:
            options["delete_source_branch"] = False
        if "expected_target_sha" in params:
            options["expected_target_sha"] = cur_target_sha
        if stop_event is not None and stop_event.is_set():
            _end_merge(StepStatus.FAILED, "Landing cancelled", StepOutcomeCode.MERGE_CANCELLED)
            return None, "", "Landing cancelled", True
        merge_sha = merge(
            pr_number=pr_number,
            target_branch=spec.target_branch,
            commit_title=f"{spec.kind.value}: {spec.title} ({spec.id})",
            merge_strategy=strategy,
            **options,
        )
    except Exception as exc:
        rechecked_pr = runtime.safe_get_pull_request(
            branch_name=run.branch_name,
            pr_number=pr_number,
            spec_id=spec.id,
            run_id=run.id,
        )
        if (
            rechecked_pr is not None
            and rechecked_pr.state == PullRequestState.MERGED
            and not validate_pr_branch_identity(spec, run.branch_name, rechecked_pr)
            and (not rechecked_pr.head_sha or rechecked_pr.head_sha == run.head_sha)
            and (rechecked_pr.merge_sha or not isinstance(runtime.host, LocalGitAdapter))
        ):
            merge_sha = (rechecked_pr.merge_sha or "").strip() or "merged"
            if not isinstance(runtime.host, LocalGitAdapter) or runtime.has_target_origin():
                with contextlib.suppress(Exception):
                    runtime.fetch_target_origin()
        else:
            code = (
                StepOutcomeCode.MERGE_CANCELLED
                if is_interrupted_exception(exc, stop_event)
                else StepOutcomeCode.MERGE_ERROR
            )
            _end_merge(StepStatus.FAILED, f"Merge failed: {exc}", code, excerpt=str(exc))
            merge_err = f"Failed to {strategy.value}-merge PR #{pr_number}: {exc}"

    if merge_err is not None:
        return None, "", merge_err, False

    assert merge_sha is not None
    if isinstance(runtime.host, LocalGitAdapter) and runtime.handoff_enabled():
        try:
            runtime.push_target_branch_to_origin(runtime.repo_root, spec.target_branch, force=False)
        except WorkspaceError as exc:
            merge_err = (
                f"Merged PR #{pr_number} locally into {spec.target_branch!r}, "
                f"but failed to push {spec.target_branch!r} to origin: {exc}"
            )
            _end_merge(StepStatus.FAILED, merge_err, StepOutcomeCode.MERGE_ERROR, excerpt=merge_err)
            return None, "", merge_err, False

    merged_summary = f"Merged PR #{pr_number} into {spec.target_branch} ({merge_sha[:8]})"
    now_ts = utc_now_iso()
    _end_merge(StepStatus.PASSED, merged_summary, StepOutcomeCode.PASSED)
    merged_run = runtime.store.update_run(
        run.model_copy(
            update={
                "phase": RunPhase.MERGED,
                "pr_approved": True,
                "merge_sha": merge_sha,
                "needs_human_gate": None,
                "status_reason": f"Merged into {spec.target_branch} ({merge_sha[:8]}).",
                "suggested_cli": None,
                "finished_at": now_ts,
            }
        )
    )
    runtime.store.append_event(
        "run.merged",
        f"Merged {spec.id} into {spec.target_branch} ({merge_sha[:8]}).",
        spec_id=spec.id,
        run_id=run.id,
        payload={"merge_sha": merge_sha, "pr_number": pr_number},
    )
    return merged_run, merged_summary, None, False
