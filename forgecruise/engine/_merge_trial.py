"""Scratch trial-merge and freshness-mergeability helpers for `MergeQueue`."""

from __future__ import annotations

import contextlib
import shutil
import threading
from pathlib import Path
from uuid import uuid4

from forgecruise.engine._helpers import (
    _excerpt,
    _format_local_verify_failure,
    call_with_optional_stop_event,
)
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CommandExecutionResult,
    RunRecord,
    SpecContract,
    StepKind,
    StepStatus,
)
from forgecruise.workspace import (
    GitWorktreeSandbox,
    TransientVerifyFailure,
    WorkspaceError,
    extract_transient_verify_failure,
)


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
    sandbox_sha: str | None = None
    with contextlib.suppress(WorkspaceError):
        sandbox_sha = runtime.sandbox.resolve_branch_sha(target_branch)
    if isinstance(runtime.host, LocalGitAdapter) and sandbox_sha != cur_target_sha and head_sha:
        proc = runtime.run_target_git(
            [
                "merge-tree",
                "--write-tree",
                "--name-only",
                "--no-messages",
                cur_target_sha,
                head_sha,
            ],
            check=False,
        )
        if proc.returncode == 0:
            return True, [], None
        if proc.returncode == 1:
            conflicts = sorted({ln.strip() for ln in proc.stdout.splitlines()[1:] if ln.strip()})
            return False, conflicts, None
        return False, [], proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
    try:
        mergeable, conflicts, _ahead = runtime.sandbox.check_branch_mergeability(
            branch_name, target_branch
        )
    except WorkspaceError as exc:
        return False, [], str(exc)
    return mergeable, conflicts, None


def _detached_trial_merge_against_sha(
    runtime: EngineRuntime,
    head_sha: str,
    target_sha: str,
    target_branch: str,
    verify_cmd: str,
    *,
    stop_event: threading.Event | None = None,
) -> CommandExecutionResult:
    base_dir = (
        (runtime.sandbox.state_dir or runtime.sandbox.worktrees_root.parent)
        if isinstance(runtime.sandbox, GitWorktreeSandbox)
        else runtime.repo_root / ".forgecruise" / "state"
    )
    scratch = base_dir / "trial-merge-scratch" / uuid4().hex
    scratch.parent.mkdir(parents=True, exist_ok=True)
    try:
        with runtime.repo_locks.git_admin():
            runtime.run_target_git(
                ["worktree", "add", "--detach", "--", str(scratch), head_sha], check=True
            )
        proc = runtime.run_target_git(
            [
                "-c",
                "user.name=ForgeCruise Agent",
                "-c",
                "user.email=agent@forgecruise.local",
                "merge",
                "--no-ff",
                "--no-edit",
                target_sha,
            ],
            cwd=scratch,
            check=False,
        )
        if proc.returncode != 0:
            runtime.run_target_git(["merge", "--abort"], cwd=scratch, check=False)
            detail = proc.stderr.strip() or proc.stdout.strip()
            return CommandExecutionResult(
                command=verify_cmd,
                exit_code=1,
                stdout=proc.stdout,
                stderr=f"Trial merge with {target_branch!r} failed: {detail}",
                duration_ms=0,
            )
        return call_with_optional_stop_event(
            runtime.sandbox.run_verify, scratch, verify_cmd, stop_event=stop_event
        )
    finally:
        with runtime.repo_locks.git_admin():
            if scratch.exists():
                rm = runtime.run_target_git(
                    ["worktree", "remove", "--force", str(scratch)], check=False
                )
                if rm.returncode != 0 and scratch.exists():
                    shutil.rmtree(scratch, ignore_errors=True)
            runtime.run_target_git(["worktree", "prune"], check=False)


def _execute_scratch_trial_merge(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    worktree_path: Path | None,
    cur_target_sha: str,
    head_sha: str | None,
    verify_cmd: str,
    *,
    stop_event: threading.Event | None = None,
) -> CommandExecutionResult:
    sandbox_sha: str | None = None
    with contextlib.suppress(WorkspaceError):
        sandbox_sha = runtime.sandbox.resolve_branch_sha(spec.target_branch)
    if isinstance(runtime.host, LocalGitAdapter) and sandbox_sha != cur_target_sha and head_sha:
        return _detached_trial_merge_against_sha(
            runtime,
            head_sha,
            cur_target_sha,
            spec.target_branch,
            verify_cmd,
            stop_event=stop_event,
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
                command=verify_cmd,
                exit_code=1,
                stderr=f"Failed to prepare worktree for trial-merge verify: {exc}",
                duration_ms=0,
            )
    try:
        if head_sha and runtime.sandbox.get_head_sha(wt) != head_sha:
            return CommandExecutionResult(
                command=verify_cmd,
                exit_code=1,
                duration_ms=0,
                stderr="Trial checkout differs from reviewed PR head",
            )
        return call_with_optional_stop_event(
            runtime.sandbox.run_verify_with_trial_merge,
            wt,
            spec.target_branch,
            verify_cmd,
            stop_event=stop_event,
        )
    finally:
        if temp_wt is not None:
            runtime.sandbox.cleanup_worktree(temp_wt)


def run_trial_merge_verify(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    worktree_path: Path | None,
    cur_target_sha: str,
    head_sha: str | None,
    verify_cmd: str,
    round_num: int,
    *,
    stop_event: threading.Event | None = None,
) -> tuple[RunRecord, bool, str, TransientVerifyFailure | None]:
    step = runtime.record_step(
        run.id,
        round_num,
        StepKind.VERIFY,
        StepStatus.RUNNING,
        (
            f"Re-verifying via trial-merge with updated {spec.target_branch!r} "
            f"({cur_target_sha[:8]}): {verify_cmd}"
        ),
        finished=False,
    )
    res = _execute_scratch_trial_merge(
        runtime,
        spec,
        run,
        worktree_path,
        cur_target_sha,
        head_sha,
        verify_cmd,
        stop_event=stop_event,
    )
    transient = extract_transient_verify_failure(res)
    if res.succeeded:
        fail_log = ""
        summary = (
            f"Trial-merge verification passed against {spec.target_branch!r} ({cur_target_sha[:8]})"
        )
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
    else:
        fail_log = _format_local_verify_failure(res)
        summary = (
            f"Trial-merge verification failed against {spec.target_branch!r} "
            f"({cur_target_sha[:8]}, exit={res.exit_code})"
        )
    runtime.finish_step(
        step,
        StepStatus.PASSED if res.succeeded else StepStatus.FAILED,
        summary,
        duration_ms=res.duration_ms,
        output_excerpt=_excerpt(fail_log if not res.succeeded else res.combined_output),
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
    return run, res.succeeded, fail_log, transient


def format_trial_merge_pause_reason(
    target_branch: str,
    verify_cmd: str,
    transient: TransientVerifyFailure | None,
) -> str:
    """Build a safe human pause reason for a trial-merge verification failure."""
    if transient is not None:
        return (
            f"Trial-merge verification paused against updated {target_branch!r} "
            f"due to transient verification infra failure "
            f"({transient.reason_code}, attempts={transient.attempts}/{transient.max_attempts}; "
            f"{verify_cmd}); Auto-Fix skipped."
        )
    return f"Trial-merge verification failed against updated {target_branch!r} ({verify_cmd})."
