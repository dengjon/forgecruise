"""Pure helper functions and shared exceptions for `forgecruise.engine`."""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import inspect
import math
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from forgecruise.config import (
    BranchPolicyRule as BranchPolicyRule,
)
from forgecruise.config import (
    ProjectConfig,
    PrReportConfig,
    RunnerKind,
    VerifyProfileRule,
    WorkerRole,
)
from forgecruise.config import (
    match_branch_policy as match_branch_policy,
)
from forgecruise.config import (
    requires_human_approval as requires_human_approval,
)
from forgecruise.config import (
    resolve_merge_strategy as resolve_merge_strategy,
)
from forgecruise.config import (
    validate_branch_policy_for_spec as validate_branch_policy_for_spec,
)
from forgecruise.models import (
    CheckStatus,
    CommandExecutionResult,
    EffectiveRunnerIdentity,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    Lesson,
    NeedsHumanGate,
    PathBoundaryCheck,
    PullRequestInfo,
    ReasoningEffort,
    RunRecord,
    SpecContract,
    SpecKind,
    SpecStatus,
    StepOutcomeCode,
    compute_spec_sha,
)
from forgecruise.ports import GitHostAdapter, WorkspaceSandbox, WorktreeObserver
from forgecruise.pr_report import PrReportContext, render_structured_pr_body
from forgecruise.projections import redact_text
from forgecruise.runners._protocol import RunnerExecutionError, RunnerTimeoutError
from forgecruise.store import RuntimeStore
from forgecruise.workspace import (
    VerifyContext,
    WorkspaceError,
    _VerifyExecutionResult,
    resolve_subprocess_stop_event,
)

LessonProvider = Callable[[SpecContract], list[Lesson]]

DEFAULT_CLAIM_STALE_AFTER_SEC = 7200


class PathBoundaryViolationError(WorkspaceError):
    """Raised when `handoff_worktree` detects unauthorized or out-of-scope edits."""

    def __init__(self, boundary: PathBoundaryCheck) -> None:
        super().__init__(boundary.reason or "Path boundary violation")
        self.boundary = boundary


def _step_id() -> str:
    return f"step-{uuid4().hex[:10]}"


_INTERRUPTED_EXC_RE = re.compile(
    r"\b(?:cancel(?:led|ed|lation)?|interrupt(?:ed|ion)?|stop_event)\b",
    re.IGNORECASE,
)


def elapsed_ms_since(started_mono: float) -> int:
    """Return non-negative integer milliseconds elapsed since `started_mono`."""
    return max(0, int((time.monotonic() - started_mono) * 1000))


def is_interrupted_exception(
    exc: BaseException,
    stop_event: threading.Event | None = None,
) -> bool:
    """Return True when `exc` or `stop_event` reflects cancellation or interruption."""
    if stop_event is not None and stop_event.is_set():
        return True
    if isinstance(exc, (KeyboardInterrupt, InterruptedError)):
        return True
    if getattr(exc, "preserve_worktree", False):
        return True
    if isinstance(exc, (RunnerExecutionError, RuntimeError)):
        return bool(_INTERRUPTED_EXC_RE.search(str(exc)))
    return False


def classify_coding_failure_outcome(
    exc: BaseException,
    stop_event: threading.Event | None = None,
) -> StepOutcomeCode:
    """Classify an exceptional Coding / Auto-Fix runner exit into a canonical outcome code."""
    if isinstance(exc, RunnerTimeoutError):
        return StepOutcomeCode.CODING_TIMEOUT
    if is_interrupted_exception(exc, stop_event):
        return StepOutcomeCode.CODING_INTERRUPTED
    return StepOutcomeCode.RUNNER_ERROR


def classify_review_failure_outcome(
    exc: BaseException,
    stop_event: threading.Event | None = None,
) -> StepOutcomeCode:
    """Classify an exceptional Independent Review exit into a canonical outcome code."""
    if isinstance(exc, RunnerTimeoutError):
        return StepOutcomeCode.REVIEW_TIMEOUT
    if is_interrupted_exception(exc, stop_event):
        return StepOutcomeCode.REVIEW_INTERRUPTED
    return StepOutcomeCode.REVIEW_RUNNER_ERROR


def _excerpt(text: str, *, limit: int = 2400) -> str:
    """Return a tail-preserving head+tail excerpt (~20% head + ~80% tail) within `limit` chars."""
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    if limit <= 0:
        return ""
    marker_reserve = 36
    if limit <= marker_reserve + 16:
        return cleaned[-limit:]
    content_budget = limit - marker_reserve
    head_budget = int(content_budget * 0.2)
    head = cleaned[:head_budget]
    last_nl = head.rfind("\n")
    if last_nl > 0:
        head = head[:last_nl]
    tail_budget = content_budget - len(head)
    tail = cleaned[-tail_budget:] if tail_budget > 0 else ""
    if tail and len(cleaned) > len(head) + len(tail):
        first_nl = tail.find("\n")
        if 0 <= first_nl < len(tail) - 1:
            tail = tail[first_nl + 1 :]
    omitted = max(0, len(cleaned) - len(head) - len(tail))
    marker = f"\n... [truncated {omitted} chars] ...\n"
    return f"{head}{marker}{tail}" if head else f"{marker.lstrip()}{tail}"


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


def _format_fast_verify_failure(cmd_res: CommandExecutionResult) -> str:
    """Assemble pre-review fast_verify_cmd failure diagnostics."""
    header = f"[Pre-review fast_verify_cmd failed (exit={cmd_res.exit_code})]"
    body = cmd_res.combined_output.strip()
    return f"{header}\n{body}" if body else header


def extract_verify_timeout_reason(
    cmd_res: CommandExecutionResult,
) -> Literal["idle", "ceiling"] | None:
    """Return `'idle'` or `'ceiling'` iff `cmd_res` carries an explicit timed_out signal.

    Never infers timeout from raw exit code `124`, and stays compatible with plain
    `CommandExecutionResult` test doubles lacking `timed_out`/`timeout_reason`.
    """
    if cmd_res.succeeded or not bool(getattr(cmd_res, "timed_out", False)):
        return None
    raw_reason = getattr(cmd_res, "timeout_reason", None)
    if raw_reason == "idle":
        return "idle"
    return "ceiling"


def format_verify_timeout_tag(reason: Literal["idle", "ceiling"]) -> str:
    """Return a concise human-readable timeout classification label for verify steps."""
    if reason == "idle":
        return "verification idle timeout (no output activity)"
    return "verification timeout (wall-clock ceiling)"


def _normalize_verify_failure_fingerprint(failure_output: str) -> str:
    """Whitespace-normalized SHA-256 helper retained for `solo.py` compatibility."""
    normalized = re.sub(r"\s+", " ", failure_output.strip()).lower()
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


RunnerStage = Literal["coding", "review", "converge", "skeptic_verifier"]
RunnerRelation = Literal[
    "same_model",
    "heterogeneous_model",
    "heterogeneous_runner",
    "unknown_default",
]


def default_headless_review_kind(config: ProjectConfig) -> RunnerKind:
    """Resolve a headless `RunnerKind` paired with `coding_runner: orca` (never `orca`)."""
    coding_agent = (
        (config.orca.coding_agent if config.orca is not None else "antigravity").strip().lower()
    )
    if coding_agent == RunnerKind.CODEX.value:
        return RunnerKind.CODEX
    if coding_agent == RunnerKind.MOCK.value:
        return RunnerKind.MOCK
    return RunnerKind.ANTIGRAVITY


def _clean_optional_model(raw: Any) -> str | None:
    if isinstance(raw, str):
        cleaned = raw.strip()
        return cleaned or None
    return None


def infer_runner_kind(runner: Any) -> str:
    """Infer canonical lowercase runner kind from a `RunnerKind`, string, or runner instance."""
    if isinstance(runner, RunnerKind):
        return runner.value
    if isinstance(runner, str):
        cleaned = runner.strip().lower()
        return cleaned or "unknown"

    from forgecruise.runners.antigravity import AntigravityRunner
    from forgecruise.runners.codex import CodexRunner
    from forgecruise.runners.mock import MockRunner

    if isinstance(runner, MockRunner):
        return RunnerKind.MOCK.value
    if isinstance(runner, CodexRunner):
        return RunnerKind.CODEX.value
    if isinstance(runner, AntigravityRunner):
        return RunnerKind.ANTIGRAVITY.value

    from forgecruise.ade.orca import OrcaAgentRunner

    if isinstance(runner, OrcaAgentRunner):
        return RunnerKind.ORCA.value

    explicit = getattr(runner, "runner_kind", None)
    if isinstance(explicit, RunnerKind):
        return explicit.value
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().lower()
    return type(runner).__name__.lower()


def infer_runner_default_model(runner: Any) -> str | None:
    """Return the configured constructor-default model on a runner instance, or `None`."""
    return _clean_optional_model(getattr(runner, "model", None))


def resolve_effective_runner_identity_for_instance(
    runner: Any,
    *,
    requested_model: str | None = None,
    source: str = "request",
) -> EffectiveRunnerIdentity:
    """Resolve effective `(runner_kind, requested_model, certainty)` for a live runner instance."""
    kind = infer_runner_kind(runner)
    explicit = _clean_optional_model(requested_model)
    if explicit is not None:
        return EffectiveRunnerIdentity(
            runner_kind=kind,
            requested_model=explicit,
            identity_certainty="known",
            source=source,
        )
    ctor_model = infer_runner_default_model(runner)
    if ctor_model is not None:
        return EffectiveRunnerIdentity(
            runner_kind=kind,
            requested_model=ctor_model,
            identity_certainty="known",
            source="runner_constructor",
        )
    return EffectiveRunnerIdentity(
        runner_kind=kind,
        requested_model=None,
        identity_certainty="unknown",
        source="runner_default",
    )


def classify_runner_identity_relation(
    primary: EffectiveRunnerIdentity,
    secondary: EffectiveRunnerIdentity,
) -> RunnerRelation:
    """Classify the exact relationship between two effective runner identities.

    - Distinct runner kinds -> `"heterogeneous_runner"` (never conflated with proven distinct
      backend weights).
    - Same runner + both models known and identical -> `"same_model"`.
    - Same runner + both models known and distinct -> `"heterogeneous_model"`.
    - Same runner + one or both models `None` -> `"unknown_default"` (never claims exact
      sameness or proven diversity).
    """
    kind_a = primary.runner_kind.strip().lower()
    kind_b = secondary.runner_kind.strip().lower()
    if kind_a != kind_b:
        return "heterogeneous_runner"

    model_a = _clean_optional_model(primary.requested_model)
    model_b = _clean_optional_model(secondary.requested_model)
    if (
        primary.identity_certainty == "known"
        and secondary.identity_certainty == "known"
        and model_a is not None
        and model_b is not None
    ):
        if model_a.lower() == model_b.lower():
            return "same_model"
        return "heterogeneous_model"
    return "unknown_default"


def resolve_stage_runner_config(
    config: ProjectConfig,
    stage: RunnerStage,
    *,
    spec: SpecContract | None = None,
    execution_stage: str = "dispatch",
    runner_override: RunnerKind | None = None,
) -> tuple[RunnerKind, str | None, ReasoningEffort | None, str]:
    """Single source of truth for effective `(runner_kind, model, effort, source)` per stage."""
    if stage == "coding":
        if execution_stage == "converge":
            return resolve_stage_runner_config(
                config,
                "converge",
                spec=spec,
                execution_stage="converge",
            )
        kind = config.runner
        if spec is not None and _clean_optional_model(spec.coding_model) is not None:
            model, source = _clean_optional_model(spec.coding_model), "spec.coding_model"
        elif _clean_optional_model(config.coding_model) is not None:
            model, source = _clean_optional_model(config.coding_model), "config.coding_model"
        else:
            model, source = None, "runner_default"
        effort = (spec.coding_effort if spec is not None else None) or config.coding_effort
        return kind, model, effort, source

    if stage == "converge":
        kind = config.converge_runner or config.runner
        same_as_coding = kind == config.runner
        if spec is not None and _clean_optional_model(spec.coding_model) is not None:
            model, source = _clean_optional_model(spec.coding_model), "spec.coding_model"
        elif _clean_optional_model(config.converge_model) is not None:
            model, source = _clean_optional_model(config.converge_model), "config.converge_model"
        elif same_as_coding and _clean_optional_model(config.coding_model) is not None:
            model, source = _clean_optional_model(config.coding_model), "config.coding_model"
        else:
            model, source = None, "runner_default"
        stage_effort = config.converge_effort or (config.coding_effort if same_as_coding else None)
        effort = (spec.coding_effort if spec is not None else None) or stage_effort
        return kind, model, effort, source

    if stage == "review":
        if runner_override is not None:
            kind = runner_override
        elif config.review_runner is not None:
            kind = config.review_runner
        elif config.runner == RunnerKind.ORCA:
            kind = default_headless_review_kind(config)
        elif execution_stage == "converge" and config.converge_runner == RunnerKind.ORCA:
            kind = config.runner
        elif execution_stage == "converge" and config.converge_runner is not None:
            kind = config.converge_runner
        else:
            kind = config.runner

        sp_m = _clean_optional_model(spec.review_model) if spec is not None else None
        sp_e = spec.review_effort if spec is not None else None
        if sp_m is not None:
            model, source = sp_m, "spec.review_model"
        elif runner_override is not None:
            same = runner_override == config.runner
            if _clean_optional_model(config.review_model) is not None and (
                config.review_runner is None or config.review_runner == runner_override
            ):
                model, source = _clean_optional_model(config.review_model), "config.review_model"
            elif same and _clean_optional_model(config.coding_model) is not None:
                model, source = _clean_optional_model(config.coding_model), "config.coding_model"
            else:
                model, source = None, "runner_default"
        elif config.review_runner is not None:
            same = config.review_runner == config.runner
            if _clean_optional_model(config.review_model) is not None:
                model, source = _clean_optional_model(config.review_model), "config.review_model"
            elif same and _clean_optional_model(config.coding_model) is not None:
                model, source = _clean_optional_model(config.coding_model), "config.coding_model"
            else:
                model, source = None, "runner_default"
        elif config.runner == RunnerKind.ORCA or (
            execution_stage == "converge" and config.converge_runner == RunnerKind.ORCA
        ):
            if _clean_optional_model(config.review_model) is not None:
                model, source = _clean_optional_model(config.review_model), "config.review_model"
            elif _clean_optional_model(config.coding_model) is not None:
                model, source = _clean_optional_model(config.coding_model), "config.coding_model"
            else:
                model, source = None, "runner_default"
        elif execution_stage == "converge" and config.converge_runner is not None:
            same = config.converge_runner == config.runner
            if _clean_optional_model(config.review_model) is not None:
                model, source = _clean_optional_model(config.review_model), "config.review_model"
            elif _clean_optional_model(config.converge_model) is not None:
                model, source = (
                    _clean_optional_model(config.converge_model),
                    "config.converge_model",
                )
            elif same and _clean_optional_model(config.coding_model) is not None:
                model, source = _clean_optional_model(config.coding_model), "config.coding_model"
            else:
                model, source = None, "runner_default"
        elif execution_stage == "converge":
            if _clean_optional_model(config.review_model) is not None:
                model, source = _clean_optional_model(config.review_model), "config.review_model"
            elif _clean_optional_model(config.converge_model) is not None:
                model, source = (
                    _clean_optional_model(config.converge_model),
                    "config.converge_model",
                )
            elif _clean_optional_model(config.coding_model) is not None:
                model, source = _clean_optional_model(config.coding_model), "config.coding_model"
            else:
                model, source = None, "runner_default"
        else:
            if _clean_optional_model(config.review_model) is not None:
                model, source = _clean_optional_model(config.review_model), "config.review_model"
            elif _clean_optional_model(config.coding_model) is not None:
                model, source = _clean_optional_model(config.coding_model), "config.coding_model"
            else:
                model, source = None, "runner_default"

        if runner_override is not None:
            same_eff = runner_override == config.runner
            stage_e = (
                config.review_effort
                if (config.review_runner is None or config.review_runner == runner_override)
                else None
            ) or (config.coding_effort if same_eff else None)
        elif config.review_runner is not None:
            same_eff = config.review_runner == config.runner
            stage_e = config.review_effort or (config.coding_effort if same_eff else None)
        elif config.runner == RunnerKind.ORCA or (
            execution_stage == "converge" and config.converge_runner == RunnerKind.ORCA
        ):
            stage_e = config.review_effort or config.coding_effort
        elif execution_stage == "converge" and config.converge_runner is not None:
            same_eff = config.converge_runner == config.runner
            stage_e = (
                config.review_effort
                or config.converge_effort
                or (config.coding_effort if same_eff else None)
            )
        elif execution_stage == "converge":
            stage_e = config.review_effort or config.converge_effort or config.coding_effort
        else:
            stage_e = config.review_effort or config.coding_effort

        return kind, model, (sp_e or stage_e), source

    # stage == "skeptic_verifier"
    rev_kind, rev_model, rev_effort, rev_source = resolve_stage_runner_config(
        config,
        "review",
        spec=spec,
        execution_stage=execution_stage,
        runner_override=runner_override,
    )
    rp = config.review_policy
    kind = rp.skeptic_verifier_runner or rev_kind
    same_kind = kind == rev_kind
    explicit_model = _clean_optional_model(rp.skeptic_verifier_model)
    if explicit_model is not None:
        model, source = explicit_model, "review_policy.skeptic_verifier_model"
    elif same_kind and rev_model is not None:
        model, source = rev_model, rev_source
    else:
        model, source = None, "runner_default"
    effort = rp.skeptic_verifier_effort or (rev_effort if same_kind else None)
    return kind, model, effort, source


def resolve_effective_runner_identity(
    config: ProjectConfig,
    stage: RunnerStage,
    *,
    spec: SpecContract | None = None,
    execution_stage: str = "dispatch",
    runner_override: RunnerKind | None = None,
) -> EffectiveRunnerIdentity:
    """Resolve typed `EffectiveRunnerIdentity` for any execution stage."""
    kind, model, _effort, source = resolve_stage_runner_config(
        config,
        stage,
        spec=spec,
        execution_stage=execution_stage,
        runner_override=runner_override,
    )
    return EffectiveRunnerIdentity(
        runner_kind=kind.value,
        requested_model=model,
        identity_certainty="known" if model is not None else "unknown",
        source=source,
    )


def resolve_coding_model_effort(
    config: ProjectConfig, spec: SpecContract, *, stage: str
) -> tuple[str | None, ReasoningEffort | None]:
    _kind, model, effort, _source = resolve_stage_runner_config(
        config,
        "coding",
        spec=spec,
        execution_stage=stage,
    )
    return model, effort


def resolve_review_model_effort(
    config: ProjectConfig, spec: SpecContract | None, *, stage: str
) -> tuple[str | None, ReasoningEffort | None]:
    _kind, model, effort, _source = resolve_stage_runner_config(
        config,
        "review",
        spec=spec,
        execution_stage=stage,
    )
    return model, effort


def resolve_review_profile(
    config: ProjectConfig, *, stage: str, spec: SpecContract | None = None
) -> str:
    rev_kind, eff_m, eff_e, _source = resolve_stage_runner_config(
        config,
        "review",
        spec=spec,
        execution_stage=stage,
    )
    pol = config.review_policy
    return (
        f"{rev_kind.value}:{eff_m or 'default'}:{eff_e.value if eff_e else 'default'}:"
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


def call_with_supported_kwargs[T](
    fn: Callable[..., T],
    *args: Any,
    optional_kwargs: Mapping[str, Any] | None = None,
    **kwargs: Any,
) -> T:
    """Invoke `fn(*args, **kwargs)` forwarding only accepted non-None `optional_kwargs`."""
    merged = dict(kwargs)
    if optional_kwargs:
        candidates = {k: v for k, v in optional_kwargs.items() if v is not None}
        if candidates:
            try:
                sig = inspect.signature(fn)
            except (TypeError, ValueError):
                sig = None
            if sig is not None:
                params = sig.parameters
                accepts_var_kw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                )
                for key, val in candidates.items():
                    if accepts_var_kw or (
                        key in params
                        and params[key].kind
                        in (
                            inspect.Parameter.POSITIONAL_OR_KEYWORD,
                            inspect.Parameter.KEYWORD_ONLY,
                        )
                    ):
                        merged[key] = val
    return fn(*args, **merged)


def call_with_optional_stop_event[T](
    fn: Callable[..., T],
    *args: Any,
    stop_event: threading.Event | None = None,
    verify_context: VerifyContext | None = None,
    timeout_sec: int | None = None,
    **kwargs: Any,
) -> T:
    """Invoke `fn(*args, **kwargs)` forwarding only supported optional runtime kwargs."""
    sub_stop = resolve_subprocess_stop_event(stop_event)
    return call_with_supported_kwargs(
        fn,
        *args,
        optional_kwargs={
            "stop_event": sub_stop,
            "verify_context": verify_context,
            "timeout_sec": timeout_sec,
        },
        **kwargs,
    )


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
    safe_comment = redact_text(comment) if comment else ""
    with contextlib.suppress(Exception):
        observer.on_worktree_status(
            Path(worktree_path),
            status=status,
            comment=safe_comment,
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
    if requires_human_approval(config, target_branch) and not pr.approved:
        return False
    if config.require_checks_on_unprotected:
        return pr.checks_status == CheckStatus.PASSED
    return pr.checks_status != CheckStatus.FAILED


def check_merge_after_prerequisites(
    spec: SpecContract, specs_by_id: Mapping[str, SpecContract]
) -> tuple[list[str], list[str]]:
    """Return `(closed_ids, pending_ids)` for `spec.merge_after` using Git Spec contracts."""
    closed_ids: list[str] = []
    pending_ids: list[str] = []
    for ma_id in spec.merge_after:
        prereq = specs_by_id.get(ma_id)
        if prereq is None:
            pending_ids.append(ma_id)
        elif prereq.status == SpecStatus.CLOSED:
            closed_ids.append(ma_id)
        elif prereq.status != SpecStatus.MERGED:
            pending_ids.append(ma_id)
    return closed_ids, pending_ids


def format_merge_after_hold_reason(
    spec_id: str,
    closed_ids: Sequence[str],
    pending_ids: Sequence[str],
) -> tuple[str, dict[str, Any]]:
    """Build deterministic structured hold reason & event payload for `merge_after`."""
    if closed_ids:
        joined = ", ".join(closed_ids)
        return (
            f"merge_after_blocked_closed: Refusing to merge {spec_id} because merge_after "
            f"prerequisite(s) {joined} are closed; update merge_after in spec.md or abort "
            f"{spec_id}.",
            {"reason_code": "merge_after_blocked_closed", "merge_after_closed": list(closed_ids)},
        )
    joined = ", ".join(pending_ids)
    return (
        f"merge_after_waiting: Waiting to merge {spec_id} until prerequisite(s) merge: {joined}.",
        {"reason_code": "merge_after_waiting", "merge_after_waiting": list(pending_ids)},
    )


def pr_approval_policy_error(
    config: ProjectConfig, spec: SpecContract, cli_flag: str = ""
) -> str | None:
    """Check approval eligibility before contacting the Git host."""
    if spec.kind == SpecKind.SPIKE:
        return (
            f"Cannot approve or merge non-mergeable SPIKE {spec.id}. "
            f"Convert it first with `forgecruise spec convert {spec.id} "
            f"--to <feat|fix|perf|refactor>{cli_flag}` or abandon it with "
            f"`forgecruise run abort {spec.id}{cli_flag}`."
        )
    return validate_branch_policy_for_spec(config, spec)


def format_spike_pause(spec_id: str, cli_flag: str = "") -> tuple[str, str]:
    """Return `(reason, suggested_cli)` for pausing a non-mergeable `SpecKind.SPIKE`."""
    reason = (
        f"Non-mergeable SPIKE {spec_id} passed verification and 0-lessons review. "
        f"Inspect findings, then either convert (`forgecruise spec convert {spec_id} "
        f"--to <feat|fix|perf|refactor>{cli_flag}`) or abandon (`forgecruise run abort "
        f"{spec_id}{cli_flag}` and set status: closed in spec.md)."
    )
    suggested_cli = f"forgecruise spec convert {spec_id} --to feat{cli_flag}"
    return reason, suggested_cli


class VerifyProfileError(ValueError):
    """Raised when verify-profile escalation or active forced-profile resolution fails."""


@dataclass(frozen=True)
class ResolvedVerifyPlan:
    """Unified verification plan driving profile context, command tuple, fast gate, and timeout."""

    effective_profile: VerifyProfileRule | None
    branch_profile: VerifyProfileRule | None
    forced_profile: VerifyProfileRule | None
    forced_verify_profile_name: str | None
    commands: tuple[str, ...]
    fast_verify_cmd: str | None
    timeout_sec: int
    escalated: bool

    @property
    def profile_name(self) -> str | None:
        return self.effective_profile.name if self.effective_profile is not None else None

    @property
    def reads_stage(self) -> bool:
        return any(
            variable in command
            for command in (*self.commands, self.fast_verify_cmd or "")
            for variable in ("FORGECRUISE_VERIFY_STAGE", "FORGECRUISE_CHANGED_FILES_FILE")
        )

    @property
    def display_command(self) -> str:
        return format_verify_commands(self.commands)


def format_verify_commands(commands: Sequence[str]) -> str:
    """Format 1- or 2-command verification tuples cleanly without shell concatenation."""
    if not commands:
        return ""
    if len(commands) == 1:
        return commands[0]
    total = len(commands)
    return " | ".join(f"[{idx}/{total}] {cmd}" for idx, cmd in enumerate(commands, start=1))


def match_verify_profile(
    config: ProjectConfig, target_branch: str | None
) -> VerifyProfileRule | None:
    """Return the first `VerifyProfileRule` matching `target_branch` via `fnmatchcase`."""
    if not target_branch:
        return None
    for rule in config.verify_profiles:
        if any(fnmatch.fnmatchcase(target_branch, pattern) for pattern in rule.branches):
            return rule
    return None


def find_verify_profile_by_name(
    config: ProjectConfig, profile_name: str | None
) -> VerifyProfileRule | None:
    """Look up a `VerifyProfileRule` by exact stripped name."""
    if not isinstance(profile_name, str):
        return None
    cleaned = profile_name.strip()
    if not cleaned:
        return None
    for rule in config.verify_profiles:
        if rule.name == cleaned:
            return rule
    return None


def profile_authoritative_verify_cmd(profile: VerifyProfileRule) -> str | None:
    """Return authoritative verify command (`converge_verify_cmd` or `default_verify_cmd`)."""
    return profile.converge_verify_cmd or profile.default_verify_cmd


def _profile_stage_verify_cmd(
    profile: VerifyProfileRule,
    *,
    stage: str,
    fallback_to_converge: bool = False,
) -> str | None:
    if stage == "converge":
        return profile.converge_verify_cmd or profile.default_verify_cmd
    if fallback_to_converge:
        return (
            profile.dispatch_verify_cmd or profile.converge_verify_cmd or profile.default_verify_cmd
        )
    return profile.dispatch_verify_cmd or profile.default_verify_cmd


def _require_active_forced_profile(
    config: ProjectConfig, forced_verify_profile: str | None
) -> VerifyProfileRule | None:
    if forced_verify_profile is None:
        return None
    if not isinstance(forced_verify_profile, str):
        raise VerifyProfileError("Active forced_verify_profile must be a string.")
    cleaned = forced_verify_profile.strip()
    if not cleaned:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in forced_verify_profile):
        raise VerifyProfileError(
            "Active forced_verify_profile contains invalid control characters."
        )
    rule = find_verify_profile_by_name(config, cleaned)
    if rule is None:
        raise VerifyProfileError(
            f"Active forced_verify_profile {cleaned!r} no longer exists in config.verify_profiles."
        )
    if profile_authoritative_verify_cmd(rule) is None:
        raise VerifyProfileError(
            f"Active forced_verify_profile {cleaned!r} defines neither "
            "converge_verify_cmd nor default_verify_cmd."
        )
    return rule


def validate_verify_profile_escalation(
    config: ProjectConfig,
    spec: SpecContract,
    target_profile_name: str,
    *,
    current_forced_profile: str | None = None,
) -> tuple[str | None, int, int, bool]:
    """Validate monotonic escalation -> `(baseline_name, baseline_rank, target_rank, changed)`.

    - Target profile must exist in `config.verify_profiles` and define `converge_verify_cmd` or
      `default_verify_cmd`.
    - Active `current_forced_profile` (if any) must also still exist and define a command.
    - Baseline is the stronger of the branch-matching `VerifyProfileRule` and active
      `current_forced_profile` (unprofiled baseline has rank `-1`).
    - Same name as baseline -> idempotent no-op (`changed=False`).
    - Otherwise requires strict `target.rank > baseline_rank` (rejects equal-rank different names
      and downgrades fail-closed).
    """
    if not isinstance(target_profile_name, str) or not target_profile_name.strip():
        raise VerifyProfileError("Verify profile name cannot be empty or whitespace-only.")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in target_profile_name):
        raise VerifyProfileError("Verify profile name cannot contain control characters.")
    clean_target = target_profile_name.strip()
    target_rule = find_verify_profile_by_name(config, clean_target)
    if target_rule is None:
        raise VerifyProfileError(
            f"Unknown verify profile {clean_target!r}: not defined in config.verify_profiles."
        )
    if profile_authoritative_verify_cmd(target_rule) is None:
        raise VerifyProfileError(
            f"Verify profile {clean_target!r} defines neither converge_verify_cmd nor "
            "default_verify_cmd and cannot be used for escalation."
        )

    branch_rule = match_verify_profile(config, spec.target_branch)
    forced_rule = _require_active_forced_profile(config, current_forced_profile)

    baseline_rule: VerifyProfileRule | None
    if branch_rule is not None and forced_rule is not None:
        baseline_rule = branch_rule if branch_rule.rank > forced_rule.rank else forced_rule
    elif forced_rule is not None:
        baseline_rule = forced_rule
    else:
        baseline_rule = branch_rule

    baseline_name = baseline_rule.name if baseline_rule is not None else None
    baseline_rank = baseline_rule.rank if baseline_rule is not None else -1

    if baseline_name is not None and target_rule.name == baseline_name:
        return baseline_name, baseline_rank, target_rule.rank, False

    if target_rule.rank == baseline_rank:
        raise VerifyProfileError(
            f"Cannot switch verify profile from {baseline_name!r} (rank={baseline_rank}) "
            f"to equal-rank profile {target_rule.name!r} (rank={target_rule.rank}); "
            "strict upward escalation (target.rank > current.rank) is required."
        )
    if target_rule.rank < baseline_rank:
        raise VerifyProfileError(
            f"Cannot downgrade verify profile from {baseline_name!r} (rank={baseline_rank}) "
            f"to {target_rule.name!r} (rank={target_rule.rank}); "
            "monotonic upward escalation is required."
        )
    return baseline_name, baseline_rank, target_rule.rank, True


def resolve_verify_plan(
    config: ProjectConfig,
    spec: SpecContract,
    *,
    stage: str,
    forced_verify_profile: str | None = None,
    cli_cmd: str | None = None,
) -> ResolvedVerifyPlan:
    """Resolve effective profile, ordered command tuple, fast command, and timeout uniformly."""
    branch_rule = match_verify_profile(config, spec.target_branch)
    forced_rule = _require_active_forced_profile(config, forced_verify_profile)
    clean_forced = forced_rule.name if forced_rule is not None else None

    effective_profile: VerifyProfileRule | None
    if forced_rule is not None and branch_rule is not None:
        effective_profile = branch_rule if branch_rule.rank > forced_rule.rank else forced_rule
    elif forced_rule is not None:
        effective_profile = forced_rule
    else:
        effective_profile = branch_rule

    spec_timeout = (
        branch_rule.timeout_sec
        if branch_rule is not None and branch_rule.timeout_sec is not None
        else config.verify_timeout_sec
    )
    if forced_rule is not None:
        forced_timeout = (
            forced_rule.timeout_sec
            if forced_rule.timeout_sec is not None
            else config.verify_timeout_sec
        )
        eff_timeout = (
            effective_profile.timeout_sec
            if effective_profile is not None and effective_profile.timeout_sec is not None
            else config.verify_timeout_sec
        )
        timeout_sec = max(spec_timeout, forced_timeout, eff_timeout)
    else:
        timeout_sec = spec_timeout

    if spec.fast_verify_cmd:
        fast_cmd: str | None = spec.fast_verify_cmd
    elif effective_profile is not None and effective_profile.fast_verify_cmd:
        fast_cmd = effective_profile.fast_verify_cmd
    elif forced_rule is not None and forced_rule.fast_verify_cmd:
        fast_cmd = forced_rule.fast_verify_cmd
    elif branch_rule is not None and branch_rule.fast_verify_cmd:
        fast_cmd = branch_rule.fast_verify_cmd
    else:
        fast_cmd = config.fast_verify_cmd

    commands: tuple[str, ...]
    if cli_cmd is not None and cli_cmd.strip():
        commands = (cli_cmd.strip(),)
    elif forced_rule is not None:
        prof_cmd: str | None = None
        if effective_profile is not None and effective_profile is not forced_rule:
            prof_cmd = _profile_stage_verify_cmd(
                effective_profile, stage=stage, fallback_to_converge=True
            )
        if not prof_cmd:
            prof_cmd = _profile_stage_verify_cmd(
                forced_rule, stage=stage, fallback_to_converge=True
            )
        assert prof_cmd is not None
        if spec.verify_cmd:
            spec_cmd = spec.verify_cmd.strip()
            commands = (spec_cmd,) if spec_cmd == prof_cmd else (spec_cmd, prof_cmd)
        else:
            commands = (prof_cmd,)
    elif spec.verify_cmd:
        commands = (spec.verify_cmd.strip(),)
    else:
        branch_cmd = (
            _profile_stage_verify_cmd(branch_rule, stage=stage, fallback_to_converge=False)
            if branch_rule is not None
            else None
        )
        if branch_cmd:
            commands = (branch_cmd,)
        elif stage == "converge":
            commands = (config.converge_verify_cmd or config.default_verify_cmd,)
        else:
            commands = (config.dispatch_verify_cmd or config.default_verify_cmd,)

    return ResolvedVerifyPlan(
        effective_profile=effective_profile,
        branch_profile=branch_rule,
        forced_profile=forced_rule,
        forced_verify_profile_name=clean_forced,
        commands=commands,
        fast_verify_cmd=fast_cmd,
        timeout_sec=timeout_sec,
        escalated=forced_rule is not None,
    )


def run_verify_commands_supervised(
    commands: Sequence[str],
    *,
    run_one: Callable[[str, int | None], CommandExecutionResult],
    timeout_sec: int | None = None,
    stop_event: threading.Event | None = None,
    display_command: str | None = None,
) -> CommandExecutionResult:
    """Execute 1 or 2 verification commands independently under a shared deadline budget.

    Never shell-wraps commands in `(<cmd1>) && (<cmd2>)`; each command runs via `run_one`
    as its own supervised subprocess. Command 2 runs ONLY if Command 1 exits 0, `stop_event`
    is unset, and positive shared deadline remains.
    """
    cmd_tuple = tuple(commands)
    if not cmd_tuple:
        raise ValueError("Verification command tuple cannot be empty.")
    if len(cmd_tuple) == 1:
        return run_one(cmd_tuple[0], timeout_sec)

    total = len(cmd_tuple)
    label = display_command or format_verify_commands(cmd_tuple)
    sub_stop = resolve_subprocess_stop_event(stop_event)
    started_mono = time.monotonic()
    deadline_mono = (started_mono + float(timeout_sec)) if timeout_sec is not None else None
    stdout_parts: list[str] = []
    stderr_parts: list[str] = []
    total_duration_ms = 0
    identities: list[str | None] = []

    def _is_cancelled() -> bool:
        return bool(
            (stop_event is not None and stop_event.is_set())
            or (sub_stop is not None and sub_stop.is_set())
        )

    def _join(parts: list[str]) -> str:
        return "\n".join(parts)

    for idx, cmd in enumerate(cmd_tuple, start=1):
        if _is_cancelled():
            stderr_parts.append(
                f"[verify {idx}/{total}] Verification cancelled by stop signal before execution"
            )
            return _VerifyExecutionResult.create(
                command=label,
                exit_code=143,
                stdout=_join(stdout_parts),
                stderr=_join(stderr_parts),
                duration_ms=max(total_duration_ms, elapsed_ms_since(started_mono)),
                cancelled=True,
            )

        step_timeout: int | None = timeout_sec
        if deadline_mono is not None:
            remaining = deadline_mono - time.monotonic()
            if remaining <= 0:
                stderr_parts.append(
                    f"[verify {idx}/{total}] Verification timed out after shared deadline "
                    f"({timeout_sec}s) before command {idx}/{total}"
                )
                return _VerifyExecutionResult.create(
                    command=label,
                    exit_code=124,
                    stdout=_join(stdout_parts),
                    stderr=_join(stderr_parts),
                    duration_ms=max(total_duration_ms, elapsed_ms_since(started_mono)),
                    timed_out=True,
                    timeout_reason="ceiling",
                )
            assert timeout_sec is not None
            step_timeout = max(1, min(timeout_sec, math.ceil(remaining)))

        res = run_one(cmd, step_timeout)
        total_duration_ms += max(0, res.duration_ms)
        if res.stdout.strip():
            stdout_parts.append(f"[verify {idx}/{total}: {cmd}]\n{res.stdout.strip()}")
        if res.stderr.strip():
            stderr_parts.append(f"[verify {idx}/{total}: {cmd}]\n{res.stderr.strip()}")
        identities.append(getattr(res, "runtime_identity", None))

        if not res.succeeded:
            if isinstance(res, _VerifyExecutionResult):
                return _VerifyExecutionResult.create(
                    command=label,
                    exit_code=res.exit_code,
                    stdout=_join(stdout_parts),
                    stderr=_join(stderr_parts),
                    duration_ms=total_duration_ms,
                    runtime_identity=res.runtime_identity,
                    attempts=res.attempts,
                    max_attempts=res.max_attempts,
                    transient_reason_code=res.transient_reason_code,
                    transient_exhausted=res.transient_exhausted,
                    timed_out=res.timed_out,
                    timeout_reason=res.timeout_reason,
                    cancelled=res.cancelled,
                )
            return _VerifyExecutionResult.create(
                command=label,
                exit_code=res.exit_code,
                stdout=_join(stdout_parts),
                stderr=_join(stderr_parts),
                duration_ms=total_duration_ms,
                runtime_identity=getattr(res, "runtime_identity", None),
            )

    if len(set(identities)) != 1:
        stderr_parts.append("Verification runtime identity changed between commands.")
        return _VerifyExecutionResult.create(
            command=label,
            exit_code=1,
            stdout=_join(stdout_parts),
            stderr=_join(stderr_parts),
            duration_ms=total_duration_ms,
            transient_reason_code="verify_executor_error",
            transient_exhausted=True,
        )
    return _VerifyExecutionResult.create(
        command=label,
        exit_code=0,
        stdout=_join(stdout_parts),
        stderr=_join(stderr_parts),
        duration_ms=total_duration_ms,
        runtime_identity=identities[0],
    )


_SCOPED_FORCED_VERIFY_PROFILE = threading.local()


@contextlib.contextmanager
def scoped_forced_verify_profile(spec_id: str, forced_verify_profile: str | None) -> Iterator[None]:
    """Bind an active `forced_verify_profile` for `spec_id` on the current thread."""
    stack: list[tuple[str, str | None]] | None = getattr(
        _SCOPED_FORCED_VERIFY_PROFILE, "stack", None
    )
    if stack is None:
        stack = []
        _SCOPED_FORCED_VERIFY_PROFILE.stack = stack
    stack.append((spec_id.strip().upper(), forced_verify_profile))
    try:
        yield
    finally:
        stack.pop()


def _lookup_scoped_forced_verify_profile(spec_id: str) -> str | None:
    stack: list[tuple[str, str | None]] | None = getattr(
        _SCOPED_FORCED_VERIFY_PROFILE, "stack", None
    )
    if not stack:
        return None
    norm = spec_id.strip().upper()
    for item_id, profile_name in reversed(stack):
        if item_id == norm:
            return profile_name
    return None


def resolve_verify_cmd(
    config: ProjectConfig,
    spec: SpecContract,
    *,
    stage: str,
    cli_cmd: str | None = None,
    forced_verify_profile: str | None = None,
) -> str:
    """Resolve effective `verify_cmd` display string via `resolve_verify_plan`."""
    effective_forced = (
        forced_verify_profile
        if forced_verify_profile is not None
        else _lookup_scoped_forced_verify_profile(spec.id)
    )
    return resolve_verify_plan(
        config,
        spec,
        stage=stage,
        forced_verify_profile=effective_forced,
        cli_cmd=cli_cmd,
    ).display_command


def resolve_fast_verify_cmd(
    config: ProjectConfig,
    spec: SpecContract,
    *,
    forced_verify_profile: str | None = None,
) -> str | None:
    """Resolve optional pre-review `fast_verify_cmd` via `resolve_verify_plan`."""
    return resolve_verify_plan(
        config,
        spec,
        stage="dispatch",
        forced_verify_profile=forced_verify_profile,
    ).fast_verify_cmd


def resolve_verify_timeout_sec(
    config: ProjectConfig,
    spec: SpecContract,
    *,
    forced_verify_profile: str | None = None,
) -> int:
    """Resolve effective verify timeout via `resolve_verify_plan`."""
    return resolve_verify_plan(
        config,
        spec,
        stage="converge",
        forced_verify_profile=forced_verify_profile,
    ).timeout_sec


def build_verify_context(
    config: ProjectConfig,
    spec: SpecContract,
    *,
    base_sha: str | None = None,
    target_sha: str | None = None,
    head_sha: str | None = None,
    verify_stage: str | None = None,
    forced_verify_profile: str | None = None,
) -> VerifyContext:
    """Build control-plane `VerifyContext` for a `SpecContract` verification execution."""
    plan = resolve_verify_plan(
        config,
        spec,
        stage="converge" if verify_stage == "converge" else "dispatch",
        forced_verify_profile=forced_verify_profile,
    )
    return VerifyContext(
        target_branch=spec.target_branch,
        base_sha=base_sha,
        head_sha=head_sha,
        target_sha=target_sha,
        spec_id=spec.id,
        spec_kind=spec.kind.value,
        verify_stage=verify_stage,
        verify_profile=plan.profile_name,
    )


def run_worktree_verify(
    sandbox: WorkspaceSandbox,
    config: ProjectConfig,
    spec: SpecContract,
    worktree_path: Path,
    *,
    stage: str = "dispatch",
    verify_cmd: str | None = None,
    verify_stage: str | None = None,
    forced_verify_profile: str | None = None,
    stop_event: threading.Event | None = None,
) -> CommandExecutionResult:
    """Resolve verify plan and execute 1 or 2 supervised verification commands."""
    plan = resolve_verify_plan(
        config,
        spec,
        stage=stage,
        forced_verify_profile=forced_verify_profile,
        cli_cmd=verify_cmd,
    )
    resolved_base: str | None = None
    resolved_target: str | None = None
    resolved_head: str | None = None
    with contextlib.suppress(WorkspaceError, OSError):
        resolved_base = sandbox.resolve_base_sha(worktree_path, spec.target_branch)
    with contextlib.suppress(WorkspaceError, OSError, AttributeError):
        resolved_target = sandbox.resolve_branch_sha(spec.target_branch)
    with contextlib.suppress(WorkspaceError, OSError):
        resolved_head = sandbox.get_head_sha(worktree_path)
    exec_stage = (
        verify_stage if verify_stage is not None else ("promotion" if spec.is_promotion else stage)
    )
    verify_ctx = VerifyContext(
        target_branch=spec.target_branch,
        base_sha=resolved_base,
        head_sha=resolved_head,
        target_sha=resolved_target,
        spec_id=spec.id,
        spec_kind=spec.kind.value,
        verify_stage=exec_stage,
        verify_profile=plan.profile_name,
    )
    return run_verify_commands_supervised(
        plan.commands,
        run_one=lambda cmd, step_timeout: call_with_optional_stop_event(
            sandbox.run_verify,
            worktree_path,
            cmd,
            stop_event=stop_event,
            verify_context=verify_ctx,
            timeout_sec=step_timeout,
        ),
        timeout_sec=plan.timeout_sec,
        stop_event=stop_event,
        display_command=plan.display_command,
    )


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


COMMIT_STATUS_DESCRIPTION_MAX_CHARS = 140


def format_commit_status_description(
    *,
    target_branch: str | None = None,
    target_sha: str | None = None,
    profile_name: str | None = None,
    detail: str = "",
    max_chars: int = COMMIT_STATUS_DESCRIPTION_MAX_CHARS,
) -> str:
    """Format a bounded redacted commit-status description with key metadata first.

    Places `target=<branch> base=<target_sha[:12]> profile=<name>` ahead of free-form
    `detail` so GitHub's 140-char truncation preserves critical verification metadata.
    """
    parts: list[str] = []
    if target_branch and target_branch.strip():
        parts.append(f"target={target_branch.strip()}")
    if target_sha and target_sha.strip():
        parts.append(f"base={target_sha.strip()[:12]}")
    if profile_name and profile_name.strip():
        parts.append(f"profile={profile_name.strip()}")
    prefix = " ".join(parts)
    clean_detail = re.sub(r"\s+", " ", detail).strip() if detail else ""
    if prefix and clean_detail:
        raw = f"{prefix} | {clean_detail}"
    elif prefix:
        raw = prefix
    else:
        raw = clean_detail
    redacted = re.sub(r"\s+", " ", redact_text(raw)).strip()
    if max_chars <= 0:
        return ""
    if len(redacted) <= max_chars:
        return redacted
    if max_chars <= 3:
        return redacted[:max_chars]
    return redacted[: max_chars - 3].rstrip() + "..."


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
