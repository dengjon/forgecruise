"""Decomposed ForgeCruise autonomous workflow engine package."""

from __future__ import annotations

from forgecruise.engine._coding import CodingExecutor, SpecImmutabilityGuard
from forgecruise.engine._helpers import (
    DEFAULT_CLAIM_STALE_AFTER_SEC,
    LessonProvider,
    PathBoundaryViolationError,
    _excerpt,
    _format_local_verify_failure,
    _format_verify_failure,
    _matches_owner,
    _normalize_verify_failure_fingerprint,
    _normalize_worker_role,
    _step_id,
    build_pr_report_context,
    collect_run_pr_evidence,
    render_pr_body,
)
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.engine.convergence import ConvergenceConfig, ConvergenceLoop, ConvergenceOutcome
from forgecruise.engine.merge_queue import MergeOutcome, MergeQueue
from forgecruise.engine.planner import WorkPlan, WorkPlanner
from forgecruise.engine.promotion import PromotionCoordinator
from forgecruise.engine.reconciler import RunReconciler
from forgecruise.engine.workflow import WorkflowEngine

__all__ = [
    "CodingExecutor",
    "ConvergenceConfig",
    "ConvergenceLoop",
    "ConvergenceOutcome",
    "DEFAULT_CLAIM_STALE_AFTER_SEC",
    "EngineRuntime",
    "LessonProvider",
    "MergeOutcome",
    "MergeQueue",
    "PathBoundaryViolationError",
    "PromotionCoordinator",
    "RunReconciler",
    "SpecImmutabilityGuard",
    "WorkPlan",
    "WorkPlanner",
    "WorkflowEngine",
    "_excerpt",
    "_format_local_verify_failure",
    "_format_verify_failure",
    "_matches_owner",
    "_normalize_verify_failure_fingerprint",
    "_normalize_worker_role",
    "_step_id",
    "build_pr_report_context",
    "collect_run_pr_evidence",
    "render_pr_body",
]
