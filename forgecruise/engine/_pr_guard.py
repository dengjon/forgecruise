"""Shared PR identity and publication checks for landing and recovery."""

from forgecruise.engine._runtime import EngineRuntime
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import PullRequestInfo, PullRequestState, RunRecord, SpecContract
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
    runtime: EngineRuntime, spec: SpecContract, run: RunRecord, number: int
) -> str | None:
    """Recheck the exact PR after trial verification while the landing lock is held."""
    pr = runtime.safe_get_pull_request(
        branch_name=run.branch_name, pr_number=number, spec_id=spec.id, run_id=run.id
    )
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
