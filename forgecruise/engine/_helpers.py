"""Pure helper functions and shared exceptions for `forgecruise.engine`."""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import re
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from forgecruise.config import ProjectConfig, PrReportConfig, RunnerKind, WorkerRole
from forgecruise.models import (
    CheckStatus,
    CommandExecutionResult,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    Lesson,
    MergeStrategy,
    NeedsHumanGate,
    PathBoundaryCheck,
    PullRequestInfo,
    ReasoningEffort,
    RunPhase,
    RunRecord,
    SpecContract,
    StepKind,
    StepStatus,
    compute_spec_sha,
)
from forgecruise.ports import GitHostAdapter, WorkspaceSandbox, WorktreeObserver
from forgecruise.pr_report import (
    CodingPrNotes,
    PromotionMemberRow,
    PrReportContext,
    render_structured_pr_body,
)
from forgecruise.store import RuntimeStore
from forgecruise.workspace import WorkspaceError, resolve_subprocess_stop_event

LessonProvider = Callable[[SpecContract], list[Lesson]]

DEFAULT_CLAIM_STALE_AFTER_SEC = 7200


class PathBoundaryViolationError(WorkspaceError):
    """Raised when `handoff_worktree` detects unauthorized or out-of-scope edits."""

    def __init__(self, boundary: PathBoundaryCheck) -> None:
        super().__init__(boundary.reason or "Path boundary violation")
        self.boundary = boundary


def _step_id() -> str:
    return f"step-{uuid4().hex[:10]}"


def _excerpt(text: str, *, limit: int = 2400) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[:limit]}\n... [truncated]"


_VERIFY_ISO_TS_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
)
_VERIFY_TIME_RE = re.compile(r"\b\d{2}:\d{2}:\d{2}(?:\.\d+)?\b")
_VERIFY_HEAD_SHA_RE = re.compile(r"\bhead=[0-9a-fA-F]{7,40}\b")
_VERIFY_ACTIONS_URL_RE = re.compile(r"actions/runs/\d+(?:/job/\d+)?", re.IGNORECASE)
_VERIFY_ACTIONS_RUN_HEADER_RE = re.compile(r"github actions run \d+", re.IGNORECASE)
_VERIFY_TMP_PATH_RE = re.compile(r"(?:/private)?/(?:tmp|var/folders)/[^\s:'\"<>|]+")
_VERIFY_PYTEST_TMP_RE = re.compile(r"pytest-of-[^\s/]+/pytest-\d+")
_VERIFY_HEX_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{6,}")
_VERIFY_DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|secs|seconds|min)\b")


def _format_verify_failure(
    cmd_res: CommandExecutionResult,
    refreshed_pr: PullRequestInfo,
    *,
    remote_ci_log: str = "",
) -> str:
    """Assemble local verify_cmd and remote CI failure diagnostics without short-circuiting."""
    sections: list[str] = []
    if not cmd_res.succeeded:
        local_header = f"[Local verify_cmd failed (exit={cmd_res.exit_code})]"
        local_body = cmd_res.combined_output.strip()
        sections.append(f"{local_header}\n{local_body}" if local_body else local_header)

    if refreshed_pr.checks_status == CheckStatus.FAILED:
        head_label = refreshed_pr.head_sha.strip() or "unknown"
        remote_lines = [f"[Remote CI checks failed (PR #{refreshed_pr.number}, head={head_label})]"]
        if refreshed_pr.checks_summary.strip():
            remote_lines.append(refreshed_pr.checks_summary.strip())
        if remote_ci_log.strip():
            remote_lines.append(remote_ci_log.strip())
        sections.append("\n".join(remote_lines))

    if not sections:
        return cmd_res.combined_output.strip() or refreshed_pr.checks_summary.strip()
    return "\n\n".join(sections)


def _format_local_verify_failure(cmd_res: CommandExecutionResult) -> str:
    """Assemble local verify_cmd failure diagnostics before a PR exists."""
    header = f"[Local verify_cmd failed (exit={cmd_res.exit_code})]"
    body = cmd_res.combined_output.strip()
    return f"{header}\n{body}" if body else header


def _normalize_verify_failure_fingerprint(failure_output: str) -> str:
    """Return a deterministic SHA-256 fingerprint stripping volatile timestamps/durations/paths."""
    text = failure_output.strip()
    if not text:
        return ""
    for pattern, repl in (
        (_VERIFY_ISO_TS_RE, "<ts>"),
        (_VERIFY_TIME_RE, "<time>"),
        (_VERIFY_HEAD_SHA_RE, "head=<sha>"),
        (_VERIFY_ACTIONS_URL_RE, "actions/runs/<id>"),
        (_VERIFY_ACTIONS_RUN_HEADER_RE, "github actions run <id>"),
        (_VERIFY_TMP_PATH_RE, "<tmp>"),
        (_VERIFY_PYTEST_TMP_RE, "<pytest-tmp>"),
        (_VERIFY_HEX_ADDR_RE, "<addr>"),
        (_VERIFY_DURATION_RE, "<dur>"),
    ):
        text = pattern.sub(repl, text)
    normalized = re.sub(r"\s+", " ", text).strip().lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest() if normalized else ""


def _normalize_worker_role(worker_role: WorkerRole | str | None, default: WorkerRole) -> WorkerRole:
    if worker_role is None:
        return default
    if isinstance(worker_role, WorkerRole):
        return worker_role
    return WorkerRole(worker_role.strip().lower())


def _matches_owner(spec: SpecContract, owner_filter: str | None) -> bool:
    if owner_filter is None or not owner_filter.strip():
        return True
    if spec.owner is None or not spec.owner.strip():
        return False
    return spec.owner.strip().lower() == owner_filter.strip().lower()


def render_pr_body(
    spec: SpecContract,
    *,
    ctx: PrReportContext | None = None,
    config: PrReportConfig | None = None,
) -> str:
    """Render clean Pull Request markdown body (`fc/state` carries cross-host state)."""
    return render_structured_pr_body(spec, ctx=ctx, config=config)


def build_promotion_member_rows(
    store: RuntimeStore, merged_members: list[SpecContract]
) -> list[PromotionMemberRow]:
    """Build `PromotionMemberRow` rollup rows from SQLite runs for `merged_members`."""
    rows: list[PromotionMemberRow] = []
    for member in merged_members:
        runs = store.list_runs(spec_id=member.id, phases=[RunPhase.MERGED])
        m_run = runs[0] if runs else store.get_latest_run_for_spec(member.id)
        rows.append(
            PromotionMemberRow(
                spec_id=member.id,
                title=member.title,
                owner=member.owner,
                pr_number=m_run.pr_number if m_run is not None else None,
                merge_sha=m_run.merge_sha if m_run is not None else None,
            )
        )
    return rows


def collect_run_pr_evidence(
    store: RuntimeStore,
    run_id: str,
) -> tuple[int, str, int, int, int | None, str]:
    """Read deterministic review & verify outcomes for `run_id` from SQLite steps/findings."""
    steps = store.list_steps(run_id)
    review_steps = [
        s
        for s in steps
        if s.kind == StepKind.REVIEW and s.status in {StepStatus.PASSED, StepStatus.FAILED}
    ]
    review_rounds = len(review_steps)
    review_summary = review_steps[-1].summary if review_steps else ""

    findings = store.list_findings(run_id)
    blocking_count = 0
    non_blocking_count = 0
    if findings:
        latest_round = max(f.round_num for f in findings)
        latest_findings = [f for f in findings if f.round_num == latest_round]
        blocking_count = sum(1 for f in latest_findings if f.severity.blocks_merge)
        non_blocking_count = len(latest_findings) - blocking_count

    verify_steps = [
        s
        for s in steps
        if s.kind == StepKind.VERIFY and s.status in {StepStatus.PASSED, StepStatus.FAILED}
    ]
    verify_duration_ms = verify_steps[-1].duration_ms if verify_steps else None
    verify_summary = verify_steps[-1].summary if verify_steps else ""
    return (
        review_rounds,
        review_summary,
        blocking_count,
        non_blocking_count,
        verify_duration_ms,
        verify_summary,
    )


def build_pr_report_context(
    config: ProjectConfig,
    spec: SpecContract,
    *,
    run: RunRecord | None = None,
    stage: str = "converge",
    branch_name: str | None = None,
    base_sha: str | None = None,
    head_sha: str | None = None,
    changed_files: list[str] | tuple[str, ...] = (),
    diff_text: str = "",
    path_boundary_passed: bool | None = None,
    path_boundary_summary: str = "",
    review_status: str = "pending",
    review_summary: str = "",
    review_rounds: int = 0,
    review_blocking_count: int = 0,
    review_non_blocking_count: int = 0,
    review_label: str = "Independent Review",
    verify_cmd: str | None = None,
    verify_status: str = "pending",
    verify_exit_code: int | None = None,
    verify_duration_ms: int | None = None,
    verify_summary: str = "",
    verify_with_trial_merge: bool = False,
    remote_ci_status: str = "pending",
    remote_ci_summary: str = "",
    coding_notes: CodingPrNotes | None = None,
    dispatch_rounds: int = 0,
) -> PrReportContext:
    """Build a control-plane `PrReportContext` grounded in config, Spec, Git, and store data."""
    effective_notes = coding_notes if config.pr_report.enable_coding_notes else None
    return PrReportContext(
        run_id=run.id if run is not None else None,
        stage=stage,
        branch_name=branch_name or (run.branch_name if run is not None else None),
        base_sha=base_sha or (run.base_sha if run is not None else None),
        head_sha=head_sha or (run.head_sha if run is not None else None),
        changed_files=tuple(changed_files),
        diff_text=diff_text,
        path_boundary_passed=path_boundary_passed,
        path_boundary_summary=path_boundary_summary,
        protected_paths=tuple(config.protected_paths),
        review_status=review_status,
        review_summary=review_summary,
        review_rounds=review_rounds,
        review_blocking_count=review_blocking_count,
        review_non_blocking_count=review_non_blocking_count,
        review_label=review_label,
        verify_cmd=verify_cmd,
        verify_status=verify_status,
        verify_exit_code=verify_exit_code,
        verify_duration_ms=verify_duration_ms,
        verify_summary=verify_summary,
        verify_with_trial_merge=verify_with_trial_merge,
        remote_ci_status=remote_ci_status,
        remote_ci_summary=remote_ci_summary,
        target_is_protected=config.is_protected_branch(spec.target_branch),
        merge_strategy=resolve_merge_strategy(config, spec).value,
        coding_notes=effective_notes,
        dispatch_rounds=dispatch_rounds,
        base_sync_strategy=spec.base_sync_strategy.value if spec.is_promotion else None,
    )


def resolve_coding_model_effort(
    config: ProjectConfig, spec: SpecContract, *, stage: str
) -> tuple[str | None, ReasoningEffort | None]:
    if stage == "converge":
        same = config.converge_runner in (None, config.runner)
        s_model = config.converge_model or (config.coding_model if same else None)
        s_effort = config.converge_effort or (config.coding_effort if same else None)
    else:
        s_model, s_effort = config.coding_model, config.coding_effort
    return (spec.coding_model or s_model, spec.coding_effort or s_effort)


def resolve_review_model_effort(
    config: ProjectConfig, spec: SpecContract | None, *, stage: str
) -> tuple[str | None, ReasoningEffort | None]:
    sp_m = spec.review_model if spec is not None else None
    sp_e = spec.review_effort if spec is not None else None
    if config.review_runner is not None:
        same = config.review_runner == config.runner
        s_m = config.review_model or (config.coding_model if same else None)
        s_e = config.review_effort or (config.coding_effort if same else None)
    elif config.runner == RunnerKind.ORCA or (
        stage == "converge" and config.converge_runner == RunnerKind.ORCA
    ):
        s_m = config.review_model or config.coding_model
        s_e = config.review_effort or config.coding_effort
    elif stage == "converge" and config.converge_runner is not None:
        same = config.converge_runner == config.runner
        s_m = (
            config.review_model or config.converge_model or (config.coding_model if same else None)
        )
        s_e = (
            config.review_effort
            or config.converge_effort
            or (config.coding_effort if same else None)
        )
    elif stage == "converge":
        s_m = config.review_model or config.converge_model or config.coding_model
        s_e = config.review_effort or config.converge_effort or config.coding_effort
    else:
        s_m = config.review_model or config.coding_model
        s_e = config.review_effort or config.coding_effort
    return (sp_m or s_m, sp_e or s_e)


def resolve_review_profile(
    config: ProjectConfig, *, stage: str, spec: SpecContract | None = None
) -> str:
    if config.review_runner is not None:
        runner_kind = config.review_runner.value
    elif config.runner == RunnerKind.ORCA:
        from forgecruise.factory import _default_headless_review_kind

        runner_kind = _default_headless_review_kind(config).value
    elif stage == "converge" and config.converge_runner == RunnerKind.ORCA:
        runner_kind = config.runner.value
    elif stage == "converge" and config.converge_runner is not None:
        runner_kind = config.converge_runner.value
    else:
        runner_kind = config.runner.value
    eff_m, eff_e = resolve_review_model_effort(config, spec, stage=stage)
    pol = config.review_policy
    return (
        f"{runner_kind}:{eff_m or 'default'}:{eff_e.value if eff_e else 'default'}:"
        f"{pol.scope_policy.value}:{pol.skeptic_verifier_mode}"
    )


def build_handoff_envelope(
    *,
    project_id: str,
    spec: SpecContract,
    run: RunRecord,
    executor_host: str,
    stage: HandoffStage,
    state: HandoffState,
    gate: NeedsHumanGate | None = None,
    reason: str = "",
    error_excerpt: str = "",
) -> HandoffEnvelope:
    return HandoffEnvelope(
        project_id=project_id,
        spec_id=spec.id,
        spec_sha=compute_spec_sha(spec),
        owner=spec.owner,
        executor_host=executor_host,
        stage=stage,
        state=state,
        gate=gate,
        reason=reason,
        error_excerpt=error_excerpt,
        branch_name=run.branch_name,
        pr_number=run.pr_number,
        pr_url=run.pr_url,
        head_sha=run.head_sha,
        dispatch_rounds=run.autofix_round,
        coding_ms=run.coding_ms + run.autofix_ms,
        local_review_ms=run.review_ms,
        lessons_used=list(run.lessons_used),
        ade_provider=run.ade_provider,
        ade_workspace_ref=run.ade_workspace_ref,
        ade_session_ref=run.coding_session_ref,
    )


def call_with_optional_stop_event[T](
    fn: Callable[..., T],
    *args: Any,
    stop_event: threading.Event | None = None,
    **kwargs: Any,
) -> T:
    """Invoke `fn(*args, **kwargs)` forwarding `stop_event` only when `fn` accepts it."""
    sub_stop = resolve_subprocess_stop_event(stop_event)
    if sub_stop is not None:
        try:
            sig = inspect.signature(fn)
            if "stop_event" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                return fn(*args, stop_event=sub_stop, **kwargs)
        except (TypeError, ValueError):
            pass
    return fn(*args, **kwargs)


def safe_get_worktree_metadata(
    sandbox: WorkspaceSandbox,
    worktree_path: Path,
    *,
    observer: WorktreeObserver | None = None,
) -> dict[str, str]:
    for target in (observer, sandbox):
        if target is None:
            continue
        for attr in ("worktree_metadata", "_worktree_metadata", "get_worktree_metadata"):
            getter = getattr(target, attr, None)
            if callable(getter):
                try:
                    meta = getter(worktree_path)
                except Exception:
                    continue
                if isinstance(meta, dict) and meta:
                    return dict(meta)
    return {}


def safe_report_worktree_status(
    observer: WorktreeObserver | None,
    worktree_path: Path | str | None,
    *,
    status: str,
    comment: str = "",
    needs_attention: bool = False,
) -> None:
    if observer is None or not worktree_path:
        return
    needs_human = bool(needs_attention or status.strip().lower() in {"needs_human", "needs-human"})
    with contextlib.suppress(Exception):
        observer.on_worktree_status(
            Path(worktree_path),
            status=status,
            comment=comment,
            needs_human=needs_human,
        )


def safe_attach_worktree_reference(
    observer: WorktreeObserver | None,
    worktree_path: Path | str | None,
    *,
    url: str | None,
    kind: str = "pull_request",
) -> None:
    if observer is None or not worktree_path or not url:
        return
    with contextlib.suppress(Exception):
        observer.on_worktree_reference(Path(worktree_path), url=url, kind=kind)


def is_pr_ready_to_merge(config: ProjectConfig, target_branch: str, pr: PullRequestInfo) -> bool:
    if not pr.mergeable:
        return False
    if config.is_protected_branch(target_branch):
        return pr.approved and pr.checks_status == CheckStatus.PASSED
    if config.require_checks_on_unprotected:
        return pr.checks_status == CheckStatus.PASSED
    return pr.checks_status != CheckStatus.FAILED


def resolve_merge_strategy(config: ProjectConfig, spec: SpecContract) -> MergeStrategy:
    if spec.merge_strategy is not None:
        return spec.merge_strategy
    if spec.is_promotion:
        return config.default_promotion_merge_strategy
    return config.default_merge_strategy


def resolve_verify_cmd(config: ProjectConfig, spec: SpecContract, *, stage: str) -> str:
    if spec.verify_cmd:
        return spec.verify_cmd
    if stage == "converge":
        return config.converge_verify_cmd or config.default_verify_cmd
    return config.dispatch_verify_cmd or config.default_verify_cmd


def safe_get_pull_request(
    host: GitHostAdapter,
    store: RuntimeStore,
    *,
    branch_name: str,
    pr_number: int | None = None,
    spec_id: str | None = None,
    run_id: str | None = None,
) -> PullRequestInfo | None:
    try:
        return host.get_pull_request(branch_name=branch_name, pr_number=pr_number)
    except Exception as exc:
        with contextlib.suppress(Exception):
            store.append_event(
                "host.warning",
                f"Transient host error fetching PR ({branch_name}): {exc}",
                spec_id=spec_id,
                run_id=run_id,
            )
        return None


def safe_post_comment(
    host: GitHostAdapter,
    store: RuntimeStore,
    *,
    pr_number: int,
    body: str,
    spec_id: str | None = None,
    run_id: str | None = None,
) -> None:
    try:
        host.post_comment(pr_number=pr_number, body=body)
    except Exception as exc:
        with contextlib.suppress(Exception):
            store.append_event(
                "host.warning",
                f"Non-fatal error posting comment on PR #{pr_number}: {exc}",
                spec_id=spec_id,
                run_id=run_id,
            )


def fetch_remote_ci_log(
    host: GitHostAdapter, pr: PullRequestInfo, *, fallback_head_sha: str
) -> str:
    getter = (
        getattr(host, "get_failed_checks_log", None)
        if pr.checks_status == CheckStatus.FAILED
        else None
    )
    if not callable(getter):
        return ""
    try:
        res = getter(pr_number=pr.number, head_sha=pr.head_sha or fallback_head_sha)
    except Exception:
        return ""
    return res if isinstance(res, str) else ""
