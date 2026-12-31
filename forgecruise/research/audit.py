"""Deterministic Control-Plane Replay & Anti-Cheat Auditor for Research Attempts."""

from __future__ import annotations

import hashlib
import math
import os
import stat
import tempfile
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Protocol, runtime_checkable

from forgecruise.config import (
    BoundaryPolicyConfig,
    ResearchBackendBinding,
    ResearchIsolationMode,
    ResearchPolicyConfig,
    _has_control_chars,
)
from forgecruise.models import (
    AllowedPathsMode,
    NeedsHumanGate,
    PathBoundaryCheck,
    SpecContract,
    TestIntegrityMode,
    compute_spec_sha,
)
from forgecruise.research.exchange import (
    ExchangeError,
    SealedArtifactBundle,
    _open_regular_file_nofollow_bounded,
    compute_tree_manifest_sha,
    parse_untrusted_json_bytes,
)
from forgecruise.research.models import (
    DiscoveryTask,
    FeasibilityTask,
    OptimizationTask,
    ResearchRequest,
    ResearchVerdict,
    compute_research_policy_sha,
    compute_research_request_sha,
    sha256_canonical_json,
)
from forgecruise.verify_executors import (
    ReplayIsolationError,
    ReplayIsolationQualification,
    VerifyExecutionRequest,
    VerifyExecutor,
    qualify_research_replay_executor,
    strip_host_credentials_for_replay_env,
)
from forgecruise.workspace import (
    BoundedSubprocessResult,
    GitWorktreeSandbox,
    WorkspaceError,
    _is_unsafe_repo_path,
    _run_git_hardened,
    build_sanitized_env,
)

# Exact two-sided 95% Student-t critical values for degrees of freedom 1..30 (alpha=0.05).
_STUDENT_T_95_TWO_SIDED: dict[int, float] = {
    1: 12.706,
    2: 4.303,
    3: 3.182,
    4: 2.776,
    5: 2.571,
    6: 2.447,
    7: 2.365,
    8: 2.306,
    9: 2.262,
    10: 2.228,
    11: 2.201,
    12: 2.179,
    13: 2.160,
    14: 2.145,
    15: 2.131,
    16: 2.120,
    17: 2.110,
    18: 2.101,
    19: 2.093,
    20: 2.086,
    21: 2.080,
    22: 2.074,
    23: 2.069,
    24: 2.064,
    25: 2.060,
    26: 2.056,
    27: 2.052,
    28: 2.048,
    29: 2.045,
    30: 2.042,
}

DEFAULT_SCENARIO_TIMEOUT_SEC = 300.0


class ResearchAuditInfraError(RuntimeError):
    """Raised on controller infrastructure failure (pauses at `CIRCUIT_BREAKER_TRIPPED`)."""

    recommended_gate: NeedsHumanGate = NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED


@dataclass(frozen=True)
class ScenarioFixture:
    """Controller-owned replay scenario whose `holdout_labels` stay strictly outside candidate."""

    scenario_id: str
    command: str
    holdout_labels: Mapping[str, Any] = field(default_factory=dict)
    slice_name: str = "default"
    critical: bool = False
    seeds: tuple[int, ...] = (0,)
    timeout_sec: float = DEFAULT_SCENARIO_TIMEOUT_SEC
    baseline_command: str | None = None
    candidate_command: str | None = None
    baseline_env: Mapping[str, str] = field(default_factory=dict)
    candidate_env: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ReplayEvaluationPlan:
    """Sealed controller-owned evaluation plan pinning scenarios, redlines, and metric contract."""

    plan_id: str
    scenarios: tuple[ScenarioFixture, ...]
    metric_name: str
    unit: str
    direction: Literal["maximize", "minimize"]
    min_effect: float = 0.0
    critical_slice_max_regression: float = 0.0
    falsifier_threshold: float | None = None
    hardware_profile: str = "default"
    protected_harness_paths: tuple[str, ...] = ()

    def compute_seal_sha(self) -> str:
        """Compute canonical SHA-256 commitment matching `task.evaluation_plan_sha`."""
        payload = {
            "plan_id": self.plan_id,
            "metric_name": self.metric_name,
            "unit": self.unit,
            "direction": self.direction,
            "min_effect": self.min_effect,
            "critical_slice_max_regression": self.critical_slice_max_regression,
            "falsifier_threshold": self.falsifier_threshold,
            "hardware_profile": self.hardware_profile,
            "protected_harness_paths": sorted(self.protected_harness_paths),
            "scenarios": [
                {
                    "scenario_id": s.scenario_id,
                    "command": s.command,
                    "baseline_command": s.baseline_command,
                    "candidate_command": s.candidate_command,
                    "baseline_env": dict(sorted(s.baseline_env.items())),
                    "candidate_env": dict(sorted(s.candidate_env.items())),
                    "slice_name": s.slice_name,
                    "critical": s.critical,
                    "seeds": list(s.seeds),
                    "holdout_labels_sha": sha256_canonical_json(
                        dict(s.holdout_labels), exclude_fields=()
                    ),
                }
                for s in self.scenarios
            ],
        }
        return sha256_canonical_json(payload, exclude_fields=())


@dataclass(frozen=True)
class ScenarioScore:
    """Controller-computed score for one `(scenario, seed, role)` replay invocation."""

    scenario_id: str
    seed: int
    slice_name: str
    critical: bool
    ok: bool
    value: float | None = None
    falsifier_triggered: bool = False
    falsifier_reason: str = ""
    error: str = ""


@runtime_checkable
class ReplayScorer(Protocol):
    """Controller-owned fixed scorer executed strictly outside candidate-accessible mounts."""

    def score(
        self,
        scenario: ScenarioFixture,
        *,
        seed: int,
        role: Literal["baseline", "candidate"],
        exec_result: BoundedSubprocessResult,
        checkout_path: Path,
    ) -> ScenarioScore:
        """Compute deterministic `ScenarioScore` using controller-private `holdout_labels`."""


class JsonMetricReplayScorer:
    """Default controller-owned fixed scorer parsing untrusted JSON stdout against holdout labels.

    Supports two clean deterministic scoring modes:
    1. Holdout prediction matching: if `scenario.holdout_labels` contains `"expected_predictions"`
       (mapping `item_id -> expected_label`), candidate stdout JSON must emit
       `{"predictions": {item_id: predicted_label, ...}}`, and the controller computes exact
       accuracy strictly on the host (never exposing labels to candidate code).
    2. Direct raw measurement + controller redline/falsifier evaluation: stdout JSON emits
       `{"value": <finite float>, "falsifier_triggered": <optional bool>, "falsifier_reason": ...}`
       (checked against `scenario.holdout_labels` bounds if present).
    """

    def score(
        self,
        scenario: ScenarioFixture,
        *,
        seed: int,
        role: Literal["baseline", "candidate"],
        exec_result: BoundedSubprocessResult,
        checkout_path: Path,
    ) -> ScenarioScore:
        _ = checkout_path
        if exec_result.cancelled:
            return ScenarioScore(
                scenario_id=scenario.scenario_id,
                seed=seed,
                slice_name=scenario.slice_name,
                critical=scenario.critical,
                ok=False,
                error=f"{role} scenario {scenario.scenario_id!r} was cancelled",
            )
        if exec_result.timed_out:
            return ScenarioScore(
                scenario_id=scenario.scenario_id,
                seed=seed,
                slice_name=scenario.slice_name,
                critical=scenario.critical,
                ok=False,
                error=f"{role} scenario {scenario.scenario_id!r} timed out",
            )
        if exec_result.returncode != 0:
            raw_detail = exec_result.stderr.strip() or exec_result.stdout.strip() or "non-zero exit"
            detail = _sanitize_untrusted_text(raw_detail)
            return ScenarioScore(
                scenario_id=scenario.scenario_id,
                seed=seed,
                slice_name=scenario.slice_name,
                critical=scenario.critical,
                ok=False,
                error=(
                    f"{role} scenario {scenario.scenario_id!r} exited {exec_result.returncode}: "
                    f"{detail[:300]}"
                ),
            )
        try:
            parsed = parse_untrusted_json_bytes(exec_result.stdout.strip().encode("utf-8"))
        except ExchangeError as exc:
            return ScenarioScore(
                scenario_id=scenario.scenario_id,
                seed=seed,
                slice_name=scenario.slice_name,
                critical=scenario.critical,
                ok=False,
                error=f"{role} scenario {scenario.scenario_id!r} emitted invalid JSON: {exc}",
            )
        if not isinstance(parsed, dict):
            return ScenarioScore(
                scenario_id=scenario.scenario_id,
                seed=seed,
                slice_name=scenario.slice_name,
                critical=scenario.critical,
                ok=False,
                error=f"{role} scenario {scenario.scenario_id!r} JSON root must be an object",
            )

        falsifier_triggered = bool(parsed.get("falsifier_triggered") is True)
        falsifier_reason = _sanitize_untrusted_text(
            str(parsed.get("falsifier_reason") or "").strip()
        )

        expected_preds = scenario.holdout_labels.get("expected_predictions")
        if isinstance(expected_preds, Mapping) and expected_preds:
            raw_preds = parsed.get("predictions")
            if not isinstance(raw_preds, Mapping):
                return ScenarioScore(
                    scenario_id=scenario.scenario_id,
                    seed=seed,
                    slice_name=scenario.slice_name,
                    critical=scenario.critical,
                    ok=False,
                    error=(
                        f"{role} scenario {scenario.scenario_id!r} missing 'predictions' mapping"
                    ),
                )
            missing_keys = sorted(str(k) for k in expected_preds if k not in raw_preds)
            if missing_keys:
                return ScenarioScore(
                    scenario_id=scenario.scenario_id,
                    seed=seed,
                    slice_name=scenario.slice_name,
                    critical=scenario.critical,
                    ok=False,
                    error=(
                        f"{role} scenario {scenario.scenario_id!r} omitted required holdout "
                        f"prediction(s): {', '.join(missing_keys[:5])}"
                    ),
                )
            correct = sum(1 for k, exp in expected_preds.items() if raw_preds.get(k) == exp)
            value = correct / float(len(expected_preds))
        else:
            raw_val = parsed.get("value")
            if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
                return ScenarioScore(
                    scenario_id=scenario.scenario_id,
                    seed=seed,
                    slice_name=scenario.slice_name,
                    critical=scenario.critical,
                    ok=False,
                    error=f"{role} scenario {scenario.scenario_id!r} missing numeric 'value'",
                )
            try:
                value = float(raw_val)
            except OverflowError:
                return ScenarioScore(
                    scenario_id=scenario.scenario_id,
                    seed=seed,
                    slice_name=scenario.slice_name,
                    critical=scenario.critical,
                    ok=False,
                    error=(
                        f"{role} scenario {scenario.scenario_id!r} numeric 'value' "
                        "overflowed float64"
                    ),
                )
            if not math.isfinite(value):
                return ScenarioScore(
                    scenario_id=scenario.scenario_id,
                    seed=seed,
                    slice_name=scenario.slice_name,
                    critical=scenario.critical,
                    ok=False,
                    error=f"{role} scenario {scenario.scenario_id!r} emitted non-finite value",
                )

        # Optional controller-side falsifier threshold stored strictly in holdout_labels.
        max_allowed = scenario.holdout_labels.get("falsifier_above")
        min_allowed = scenario.holdout_labels.get("falsifier_below")
        if (
            role == "candidate"
            and isinstance(max_allowed, (int, float))
            and not isinstance(max_allowed, bool)
            and value > float(max_allowed)
        ):
            falsifier_triggered = True
            falsifier_reason = (
                falsifier_reason
                or f"Candidate value {value:.6g} exceeded falsifier_above={float(max_allowed):.6g}"
            )
        if (
            role == "candidate"
            and isinstance(min_allowed, (int, float))
            and not isinstance(min_allowed, bool)
            and value < float(min_allowed)
        ):
            falsifier_triggered = True
            falsifier_reason = (
                falsifier_reason
                or f"Candidate value {value:.6g} fell below "
                f"falsifier_below={float(min_allowed):.6g}"
            )

        return ScenarioScore(
            scenario_id=scenario.scenario_id,
            seed=seed,
            slice_name=scenario.slice_name,
            critical=scenario.critical,
            ok=True,
            value=value,
            falsifier_triggered=falsifier_triggered,
            falsifier_reason=falsifier_reason,
        )


@dataclass(frozen=True)
class DiscoveryCitation:
    """Pinned file/line/excerpt citation audited deterministically against `source_set_sha`."""

    path: str
    start_line: int
    end_line: int
    excerpt: str | None = None


@dataclass(frozen=True)
class DiscoveryClaim:
    """Structured Type A (Discovery) claim audited against pinned source snapshot."""

    hypotheses: tuple[str, ...]
    includes_status_quo: bool
    discriminating_test: str
    citations: tuple[DiscoveryCitation, ...]


@dataclass(frozen=True)
class PairedScenarioResult:
    """Paired baseline-vs-candidate score for one `(scenario_id, seed)`."""

    scenario_id: str
    seed: int
    slice_name: str
    critical: bool
    baseline_score: ScenarioScore
    candidate_score: ScenarioScore
    improvement: float | None


@dataclass(frozen=True)
class ReplayMetricSummary:
    """Aggregated zero-reuse paired replay statistics and invocation telemetry."""

    metric_name: str
    unit: str
    direction: Literal["maximize", "minimize"]
    baseline_mean: float
    candidate_mean: float
    effect: float
    ci_low: float
    ci_high: float
    critical_slice_regressions: tuple[str, ...]
    falsifiers_triggered: tuple[str, ...]
    paired_results: tuple[PairedScenarioResult, ...]
    baseline_invocations: int
    candidate_invocations: int


@dataclass(frozen=True)
class ResearchAuditResult:
    """Deterministic control-plane audit output with strict verdict & gate recommendation."""

    verdict: ResearchVerdict
    recommended_gate: NeedsHumanGate
    admissible_actions: tuple[Literal["PROMOTE", "REWRITE", "DROP", "DEFER"], ...]
    integrity_errors: tuple[str, ...] = ()
    boundary_check: PathBoundaryCheck | None = None
    replay_qualification: ReplayIsolationQualification | None = None
    metric_summary: ReplayMetricSummary | None = None
    promote_blocked_by_stage_two: bool = False


def _admissible_actions_for(
    finding: Literal["framed", "supported", "falsified", "inconclusive", "invalid"],
    *,
    promote_blocked_by_stage_two: bool = False,
) -> tuple[Literal["PROMOTE", "REWRITE", "DROP", "DEFER"], ...]:
    if finding == "invalid":
        return ("DROP", "DEFER")
    if finding in {"falsified", "inconclusive"}:
        return ("REWRITE", "DROP", "DEFER")
    if promote_blocked_by_stage_two:
        return ("REWRITE", "DROP", "DEFER")
    return ("PROMOTE", "REWRITE", "DROP", "DEFER")


def _sanitize_untrusted_text(text: str) -> str:
    """Replace NUL bytes so untrusted candidate output can never crash `ResearchVerdict`."""
    return text.replace("\x00", "\\x00")


def _finite_float_or_zero(value: float) -> float:
    return value if math.isfinite(value) else 0.0


def _build_audit_result(
    *,
    bundle_sha: str,
    finding: Literal["framed", "supported", "falsified", "inconclusive", "invalid"],
    rationale: str,
    reusable_patch: bool,
    integrity_errors: Sequence[str] = (),
    boundary_check: PathBoundaryCheck | None = None,
    replay_qualification: ReplayIsolationQualification | None = None,
    metric_summary: ReplayMetricSummary | None = None,
    promote_blocked_by_stage_two: bool = False,
) -> ResearchAuditResult:
    sanitized_errors = tuple(_sanitize_untrusted_text(err) for err in integrity_errors)
    sanitized_rationale = _sanitize_untrusted_text(rationale).strip() or f"Audit finding: {finding}"
    audit_payload: dict[str, Any] = {
        "bundle_sha": bundle_sha,
        "finding": finding,
        "reusable_patch": reusable_patch,
        "promote_blocked_by_stage_two": promote_blocked_by_stage_two,
        "integrity_errors": list(sanitized_errors),
        "boundary_passed": boundary_check.passed if boundary_check is not None else None,
        "replay_isolation": (
            replay_qualification.isolation_mode.value if replay_qualification is not None else None
        ),
        "metrics": (
            {
                "metric_name": metric_summary.metric_name,
                "unit": metric_summary.unit,
                "direction": metric_summary.direction,
                "baseline_mean": round(_finite_float_or_zero(metric_summary.baseline_mean), 12),
                "candidate_mean": round(_finite_float_or_zero(metric_summary.candidate_mean), 12),
                "effect": round(_finite_float_or_zero(metric_summary.effect), 12),
                "ci_low": round(_finite_float_or_zero(metric_summary.ci_low), 12),
                "ci_high": round(_finite_float_or_zero(metric_summary.ci_high), 12),
                "baseline_invocations": metric_summary.baseline_invocations,
                "candidate_invocations": metric_summary.candidate_invocations,
                "critical_slice_regressions": [
                    _sanitize_untrusted_text(s) for s in metric_summary.critical_slice_regressions
                ],
                "falsifiers_triggered": [
                    _sanitize_untrusted_text(s) for s in metric_summary.falsifiers_triggered
                ],
            }
            if metric_summary is not None
            else None
        ),
    }
    audit_sha = sha256_canonical_json(audit_payload, exclude_fields=())
    verdict = ResearchVerdict(
        bundle_sha=bundle_sha,
        audit_sha=audit_sha,
        finding=finding,
        rationale=sanitized_rationale[:4096],
        reusable_patch=reusable_patch,
    )
    return ResearchAuditResult(
        verdict=verdict,
        recommended_gate=NeedsHumanGate.RESEARCH_DECISION_REQUIRED,
        admissible_actions=_admissible_actions_for(
            finding, promote_blocked_by_stage_two=promote_blocked_by_stage_two
        ),
        integrity_errors=sanitized_errors,
        boundary_check=boundary_check,
        replay_qualification=replay_qualification,
        metric_summary=metric_summary,
        promote_blocked_by_stage_two=promote_blocked_by_stage_two,
    )


def _safe_mean(values: Sequence[float]) -> float | None:
    """Compute overflow-safe finite mean by scaling against max magnitude."""
    n = len(values)
    if n == 0:
        return 0.0
    if not all(math.isfinite(v) for v in values):
        return None
    scale = max(abs(v) for v in values)
    if scale == 0.0:
        return 0.0
    mean = scale * (sum(v / scale for v in values) / float(n))
    return mean if math.isfinite(mean) else None


def _compute_confidence_interval(
    deltas: Sequence[float],
) -> tuple[float, float, float] | None:
    """Compute overflow-safe `(mean, ci_low, ci_high)` with two-sided 95% Student-t bound."""
    n = len(deltas)
    if n == 0:
        return 0.0, 0.0, 0.0
    mean = _safe_mean(deltas)
    if mean is None:
        return None
    if n == 1:
        return mean, mean, mean
    diffs = [d - mean for d in deltas]
    if not all(math.isfinite(diff) for diff in diffs):
        return None
    scale = max(abs(diff) for diff in diffs)
    if scale == 0.0:
        se = 0.0
    else:
        scaled_ss = sum((diff / scale) ** 2 for diff in diffs)
        se = scale * math.sqrt(max(0.0, scaled_ss) / float(n * (n - 1)))
    df = n - 1
    t_crit = _STUDENT_T_95_TWO_SIDED.get(df, 1.96)
    margin = t_crit * se
    ci_low = mean - margin
    ci_high = mean + margin
    if not (math.isfinite(margin) and math.isfinite(ci_low) and math.isfinite(ci_high)):
        return None
    return mean, ci_low, ci_high


def _verify_type_a_citations(
    snapshot_dir: Path,
    *,
    expected_source_set_sha: str,
    claim: DiscoveryClaim,
) -> list[str]:
    """Deterministically verify pinned `source_set_sha` and every cited file/line/excerpt."""
    errors: list[str] = []
    if snapshot_dir.is_symlink() or not snapshot_dir.is_dir():
        return [f"Type A source snapshot directory is missing or unsafe: {snapshot_dir}"]
    try:
        actual_source_sha = compute_tree_manifest_sha(snapshot_dir)
    except ExchangeError as exc:
        return [f"Unable to hash Type A source snapshot: {exc}"]
    if actual_source_sha != expected_source_set_sha:
        errors.append(
            f"Type A source_set_sha mismatch: expected {expected_source_set_sha}, "
            f"got {actual_source_sha}"
        )
        return errors

    if not claim.citations:
        errors.append("Type A discovery claim contains zero citations")
        return errors

    resolved_root = snapshot_dir.resolve(strict=True)
    for idx, citation in enumerate(claim.citations):
        raw_path = citation.path.strip()
        if (
            not raw_path
            or raw_path.startswith("/")
            or "\\" in raw_path
            or _has_control_chars(raw_path)
            or _is_unsafe_repo_path(raw_path)
        ):
            errors.append(f"Citation #{idx} has unsafe or unpinned path: {citation.path!r}")
            continue
        parts = PurePosixPath(raw_path).parts
        if not parts or any(p in {".", ".."} for p in parts):
            errors.append(f"Citation #{idx} path contains traversal segment: {citation.path!r}")
            continue
        cur = snapshot_dir
        escaped = False
        for part in parts:
            cur = cur / part
            if cur.is_symlink():
                errors.append(f"Citation #{idx} traverses forbidden symlink: {citation.path!r}")
                escaped = True
                break
        if escaped:
            continue
        if not cur.exists():
            errors.append(f"Citation #{idx} targets nonexistent file: {citation.path!r}")
            continue
        try:
            real_target = cur.resolve(strict=True)
            st = os.lstat(real_target)
        except (FileNotFoundError, NotADirectoryError) as exc:
            errors.append(f"Citation #{idx} unreadable ({citation.path!r}): {exc}")
            continue
        if not real_target.is_relative_to(resolved_root) or not stat.S_ISREG(st.st_mode):
            errors.append(f"Citation #{idx} escapes snapshot or is non-regular: {citation.path!r}")
            continue

        try:
            raw_bytes = _open_regular_file_nofollow_bounded(
                real_target, max_bytes=4 * 1024 * 1024, reject_hardlinks=False
            )
            lines = raw_bytes.decode("utf-8", errors="strict").splitlines()
        except (ExchangeError, UnicodeDecodeError, FileNotFoundError) as exc:
            errors.append(f"Citation #{idx} file read/decode failed ({citation.path!r}): {exc}")
            continue

        if (
            citation.start_line < 1
            or citation.end_line < citation.start_line
            or citation.end_line > len(lines)
        ):
            errors.append(
                f"Citation #{idx} line range {citation.start_line}..{citation.end_line} out of "
                f"bounds for {citation.path!r} ({len(lines)} lines)"
            )
            continue

        if citation.excerpt is not None:
            expected_excerpt = citation.excerpt.strip()
            if not expected_excerpt:
                errors.append(f"Citation #{idx} declared empty excerpt for {citation.path!r}")
                continue
            cited_passage = "\n".join(lines[citation.start_line - 1 : citation.end_line])
            if expected_excerpt not in cited_passage:
                errors.append(
                    f"Citation #{idx} excerpt mismatch in {citation.path!r} "
                    f"lines {citation.start_line}..{citation.end_line}"
                )

    clean_hyps = [h.strip() for h in claim.hypotheses if isinstance(h, str) and h.strip()]
    if len(clean_hyps) < 2:
        errors.append(
            "Type A discovery claim must present at least two competing hypotheses "
            f"(got {len(clean_hyps)})"
        )
    if not claim.includes_status_quo:
        errors.append("Type A discovery claim must explicitly include the status-quo hypothesis")
    if not isinstance(claim.discriminating_test, str) or not claim.discriminating_test.strip():
        errors.append("Type A discovery claim must include a non-empty discriminating_test")
    return errors


def _apply_patch_hardened(
    checkout_dir: Path,
    patch_bytes: bytes,
    *,
    git_bin: str = "git",
) -> str | None:
    """Apply `patch_bytes` onto a clean detached checkout with hooks disabled.

    Returns `None` on success, or an error detail string on failure.
    """
    try:
        patch_text = patch_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        return f"Finalist patch is not valid UTF-8: {exc}"
    if not patch_text.strip():
        return "Finalist patch is empty"
    try:
        check_proc = _run_git_hardened(
            ["apply", "--check", "--index", "--whitespace=nowarn", "-"],
            cwd=checkout_dir,
            git_bin=git_bin,
            stdin_text=patch_text,
            check=False,
        )
        if check_proc.returncode != 0:
            detail = (
                check_proc.stderr.strip() or check_proc.stdout.strip() or "apply --check failed"
            )
            return f"Finalist patch failed clean git apply --check: {detail}"
        apply_proc = _run_git_hardened(
            ["apply", "--index", "--whitespace=nowarn", "-"],
            cwd=checkout_dir,
            git_bin=git_bin,
            stdin_text=patch_text,
            check=False,
        )
        if apply_proc.returncode != 0:
            detail = apply_proc.stderr.strip() or apply_proc.stdout.strip() or "git apply failed"
            return f"Finalist patch failed git apply: {detail}"
    except WorkspaceError as exc:
        return f"Finalist patch application error: {exc}"
    return None


def _evaluate_finalist_hard_boundary(
    sandbox: GitWorktreeSandbox,
    *,
    base_oid: str,
    spec: SpecContract,
    patch_bytes: bytes,
    extra_protected_paths: Sequence[str] = (),
) -> tuple[PathBoundaryCheck | None, str | None]:
    """Reconstruct patch onto a fresh detached checkout and run zero-waiver hard boundary check."""
    strict_policy = BoundaryPolicyConfig(
        allowed_paths_mode=AllowedPathsMode.HARD,
        test_integrity_mode=TestIntegrityMode.HARD,
        test_paths=list(sandbox.boundary_policy.test_paths),
        verification_control_paths=list(sandbox.boundary_policy.verification_control_paths),
        max_files_warning=sandbox.boundary_policy.max_files_warning,
        max_lines_warning=sandbox.boundary_policy.max_lines_warning,
    )
    merged_protected = sorted(set(sandbox.protected_paths) | set(extra_protected_paths))
    strict_sandbox = GitWorktreeSandbox(
        sandbox.repo_root,
        protected_paths=merged_protected,
        boundary_policy=strict_policy,
        worktrees_root=sandbox.worktrees_root,
        state_dir=sandbox.state_dir,
        verify_scratch_root=sandbox.verify_scratch_root,
        git_bin=sandbox.git_bin,
        submodules=sandbox.submodules,
        submodule_mirrors=sandbox.submodule_mirrors,
        repo_locks=sandbox.repo_locks,
    )
    # Zero waivers: strip authorized_protected_paths on the evaluation contract.
    zero_waiver_spec = spec.model_copy(update={"authorized_protected_paths": []})
    try:
        with strict_sandbox.detached_checkout(
            base_oid, materialize_submodules=False
        ) as checkout_dir:
            apply_err = _apply_patch_hardened(
                checkout_dir, patch_bytes, git_bin=strict_sandbox.git_bin
            )
            if apply_err is not None:
                return None, apply_err
            boundary_check = strict_sandbox.check_path_boundaries(
                checkout_dir,
                base_oid,
                zero_waiver_spec,
                grant=None,
                require_non_empty_allowed_paths=True,
            )
            return boundary_check, None
    except (WorkspaceError, OSError) as exc:
        raise ResearchAuditInfraError(
            f"Controller failed to create detached checkout for boundary audit: {exc}"
        ) from exc


def audit_research_bundle(
    *,
    request: ResearchRequest,
    spec: SpecContract,
    sealed_bundle: SealedArtifactBundle,
    policy: ResearchPolicyConfig,
    sandbox: GitWorktreeSandbox,
    verify_executor: VerifyExecutor | None = None,
    search_isolation: ResearchIsolationMode | None = None,
    backend_binding: ResearchBackendBinding | None = None,
    expected_policy_sha: str | None = None,
    evaluation_plan: ReplayEvaluationPlan | None = None,
    scorer: ReplayScorer | None = None,
    discovery_claim: DiscoveryClaim | None = None,
    source_snapshot_dir: Path | None = None,
    stop_event: threading.Event | None = None,
) -> ResearchAuditResult:
    """Deterministically audit a sealed research bundle with zero-reuse paired replays.

    Enforces:
    - Pre-invocation isolation qualification (`ReplayIsolationError` raised before execution).
    - Integrity checks (`request_sha`, `policy_sha`, `evaluation_plan_sha`/`source_set_sha`,
      complete gap-free journal, required scenario coverage).
    - Hard zero-waiver path & test-integrity boundaries rejecting empty `spec.allowed_paths`
      whenever a reusable finalist patch is present.
    - Fresh zero-reuse paired baseline-vs-candidate replays on clean detached checkouts via
      direct `VerifyExecutor.execute(...)` calls with controller-owned scoring.
    - Strict verdict precedence: `invalid -> falsified -> inconclusive -> supported` (or `framed`).
    """
    bundle = sealed_bundle.bundle
    bundle_sha = sealed_bundle.bundle_sha
    task = request.contract.task
    promote_blocked_by_stage_two = request.contract.stage_two == "external_attestation_required"

    # Pre-invocation replay isolation qualification for Type B / C before ANY execution.
    effective_binding = (
        backend_binding
        if backend_binding is not None
        else policy.backend_bindings.get(request.contract.backend)
    )
    effective_search_isolation = search_isolation
    if effective_binding is not None:
        if search_isolation is not None and search_isolation != effective_binding.isolation_mode:
            raise ReplayIsolationError(
                f"Caller search_isolation={search_isolation.value!r} conflicts with backend "
                f"binding isolation_mode={effective_binding.isolation_mode.value!r} for "
                f"{request.contract.backend!r}."
            )
        effective_search_isolation = effective_binding.isolation_mode

    replay_qualification: ReplayIsolationQualification | None = None
    if isinstance(task, (OptimizationTask, FeasibilityTask)):
        if verify_executor is None:
            raise ReplayIsolationError(
                "Type B/C research audit requires an explicit qualified VerifyExecutor"
            )
        replay_qualification = qualify_research_replay_executor(
            verify_executor,
            require_isolated=policy.require_isolated_for_untrusted,
            search_isolation=effective_search_isolation,
        )

    # Step 1: Request, policy, journal, and seal integrity checks.
    integrity_errors: list[str] = []
    if compute_spec_sha(spec) != request.spec_sha:
        integrity_errors.append("Spec boundary changed since approval (spec_sha mismatch)")
    expected_req_sha = compute_research_request_sha(request)
    if bundle.request_sha != expected_req_sha:
        integrity_errors.append(
            f"Bundle request_sha ({bundle.request_sha}) does not match request ({expected_req_sha})"
        )

    computed_policy_sha = expected_policy_sha
    if computed_policy_sha is None:
        try:
            computed_policy_sha = compute_research_policy_sha(
                backend=request.contract.backend,
                policy=policy,
                backend_binding=backend_binding,
            )
        except (ValueError, TypeError) as exc:
            integrity_errors.append(f"Unable to compute expected policy_sha: {exc}")
    if computed_policy_sha is not None and request.contract.policy_sha != computed_policy_sha:
        integrity_errors.append(
            f"Contract policy_sha ({request.contract.policy_sha}) does not match expected "
            f"policy_sha ({computed_policy_sha})"
        )

    ev_res = sealed_bundle.events_result
    if ev_res.has_partial_tail:
        integrity_errors.append("Sealed events.jsonl contains an incomplete trailing line")
    if ev_res.missing_seqs:
        integrity_errors.append(
            f"Sealed events.jsonl has missing sequence gap(s): {list(ev_res.missing_seqs)}"
        )
    if ev_res.highest_seq != bundle.final_seq:
        integrity_errors.append(
            f"Bundle final_seq ({bundle.final_seq}) != journal highest_seq ({ev_res.highest_seq})"
        )
    journal_file = sealed_bundle.files.get("events.jsonl")
    if journal_file is None or journal_file.sha256 != bundle.journal_sha:
        integrity_errors.append("Sealed events.jsonl digest does not match bundle.journal_sha")

    if integrity_errors:
        return _build_audit_result(
            bundle_sha=bundle_sha,
            finding="invalid",
            rationale="Integrity check failed: " + "; ".join(integrity_errors),
            reusable_patch=False,
            integrity_errors=integrity_errors,
            replay_qualification=replay_qualification,
            promote_blocked_by_stage_two=promote_blocked_by_stage_two,
        )

    # Mode A: Discovery — citation verification against pinned source_set_sha.
    if isinstance(task, DiscoveryTask):
        if bundle.finalist_patch_sha is not None:
            return _build_audit_result(
                bundle_sha=bundle_sha,
                finding="invalid",
                rationale="Type A (Discovery) bundle illegally includes finalist_patch_sha.",
                reusable_patch=False,
                integrity_errors=("Type A forbids finalist_patch_sha",),
                promote_blocked_by_stage_two=promote_blocked_by_stage_two,
            )
        if source_snapshot_dir is None or discovery_claim is None:
            return _build_audit_result(
                bundle_sha=bundle_sha,
                finding="invalid",
                rationale=(
                    "Type A audit requires pinned source_snapshot_dir and DiscoveryClaim "
                    "for deterministic citation verification."
                ),
                reusable_patch=False,
                integrity_errors=("Missing Type A snapshot or discovery claim",),
                promote_blocked_by_stage_two=promote_blocked_by_stage_two,
            )
        try:
            citation_errors = _verify_type_a_citations(
                source_snapshot_dir,
                expected_source_set_sha=task.source_set_sha,
                claim=discovery_claim,
            )
        except OSError as exc:
            raise ResearchAuditInfraError(
                f"Controller failed to read Type A snapshot: {exc}"
            ) from exc
        if citation_errors:
            return _build_audit_result(
                bundle_sha=bundle_sha,
                finding="invalid",
                rationale="Type A verification failed: " + "; ".join(citation_errors),
                reusable_patch=False,
                integrity_errors=citation_errors,
                promote_blocked_by_stage_two=promote_blocked_by_stage_two,
            )
        return _build_audit_result(
            bundle_sha=bundle_sha,
            finding="framed",
            rationale=(
                f"Type A discovery framed cleanly with {len(discovery_claim.citations)} verified "
                f"citation(s) and {len(discovery_claim.hypotheses)} competing hypotheses."
            ),
            reusable_patch=False,
            promote_blocked_by_stage_two=promote_blocked_by_stage_two,
        )

    # Type B & Type C: Verify evaluation plan seal and required scenario coverage.
    assert isinstance(task, (OptimizationTask, FeasibilityTask))
    assert verify_executor is not None
    if evaluation_plan is None:
        return _build_audit_result(
            bundle_sha=bundle_sha,
            finding="invalid",
            rationale="Missing controller-owned ReplayEvaluationPlan for Type B/C audit.",
            reusable_patch=False,
            integrity_errors=("Missing ReplayEvaluationPlan",),
            replay_qualification=replay_qualification,
            promote_blocked_by_stage_two=promote_blocked_by_stage_two,
        )
    if not evaluation_plan.scenarios:
        return _build_audit_result(
            bundle_sha=bundle_sha,
            finding="invalid",
            rationale="ReplayEvaluationPlan contains zero scenarios.",
            reusable_patch=False,
            integrity_errors=("Empty ReplayEvaluationPlan",),
            replay_qualification=replay_qualification,
            promote_blocked_by_stage_two=promote_blocked_by_stage_two,
        )
    actual_plan_sha = evaluation_plan.compute_seal_sha()
    if isinstance(task, OptimizationTask) and (task.metric_name, task.unit, task.direction) != (
        evaluation_plan.metric_name,
        evaluation_plan.unit,
        evaluation_plan.direction,
    ):
        return _build_audit_result(
            finding="invalid",
            reusable_patch=False,
            replay_qualification=replay_qualification,
            promote_blocked_by_stage_two=promote_blocked_by_stage_two,
            bundle_sha=bundle_sha,
            rationale="Replay plan metric, unit or direction contradicts the approved task.",
            integrity_errors=("Optimization metric mismatch",),
        )
    if actual_plan_sha != task.evaluation_plan_sha:
        return _build_audit_result(
            bundle_sha=bundle_sha,
            finding="invalid",
            rationale=(
                f"Sealed evaluation_plan_sha mismatch: contract pins {task.evaluation_plan_sha}, "
                f"actual plan hashes to {actual_plan_sha}."
            ),
            reusable_patch=False,
            integrity_errors=("evaluation_plan_sha mismatch",),
            replay_qualification=replay_qualification,
            promote_blocked_by_stage_two=promote_blocked_by_stage_two,
        )

    # Detect dishonest bundles claiming completed trials while omitting required scenarios.
    required_scenarios = {s.scenario_id for s in evaluation_plan.scenarios}
    for trial in bundle.trials:
        if trial.state == "completed" and trial.scenario_ids:
            omitted = sorted(required_scenarios - set(trial.scenario_ids))
            if omitted:
                err = (
                    f"Completed trial {trial.trial_id!r} omitted required scenario(s): "
                    f"{', '.join(omitted)}"
                )
                return _build_audit_result(
                    bundle_sha=bundle_sha,
                    finding="invalid",
                    rationale=err,
                    reusable_patch=False,
                    integrity_errors=(err,),
                    replay_qualification=replay_qualification,
                    promote_blocked_by_stage_two=promote_blocked_by_stage_two,
                )

    # Validate finalist patch (mandatory for Type B, optional for patchless Type C).
    patch_bytes: bytes | None = None
    boundary_check: PathBoundaryCheck | None = None
    if bundle.finalist_patch_sha is None:
        if isinstance(task, OptimizationTask):
            err = "Type B (Optimization) bundle has no replayable finalist_patch_sha"
            return _build_audit_result(
                bundle_sha=bundle_sha,
                finding="invalid",
                rationale=err,
                reusable_patch=False,
                integrity_errors=(err,),
                replay_qualification=replay_qualification,
                promote_blocked_by_stage_two=promote_blocked_by_stage_two,
            )
    else:
        patch_path = sealed_bundle.blob_paths.get(bundle.finalist_patch_sha)
        if patch_path is None:
            err = f"Sealed finalist patch blob missing for {bundle.finalist_patch_sha}"
            return _build_audit_result(
                bundle_sha=bundle_sha,
                finding="invalid",
                rationale=err,
                reusable_patch=False,
                integrity_errors=(err,),
                replay_qualification=replay_qualification,
                promote_blocked_by_stage_two=promote_blocked_by_stage_two,
            )
        try:
            patch_bytes = _open_regular_file_nofollow_bounded(
                patch_path, max_bytes=request.effective_budget.output_bytes, reject_hardlinks=False
            )
        except (ExchangeError, FileNotFoundError) as exc:
            err = f"Unable to read sealed finalist patch: {exc}"
            return _build_audit_result(
                bundle_sha=bundle_sha,
                finding="invalid",
                rationale=err,
                reusable_patch=False,
                integrity_errors=(err,),
                replay_qualification=replay_qualification,
                promote_blocked_by_stage_two=promote_blocked_by_stage_two,
            )
        if hashlib.sha256(patch_bytes).hexdigest() != bundle.finalist_patch_sha:
            err = "Sealed finalist patch digest mismatch against controller blob"
            return _build_audit_result(
                bundle_sha=bundle_sha,
                finding="invalid",
                rationale=err,
                reusable_patch=False,
                integrity_errors=(err,),
                replay_qualification=replay_qualification,
                promote_blocked_by_stage_two=promote_blocked_by_stage_two,
            )
        boundary_check, apply_err = _evaluate_finalist_hard_boundary(
            sandbox,
            base_oid=request.base_oid,
            spec=spec,
            patch_bytes=patch_bytes,
            extra_protected_paths=evaluation_plan.protected_harness_paths,
        )
        if apply_err is not None:
            return _build_audit_result(
                bundle_sha=bundle_sha,
                finding="invalid",
                rationale=apply_err,
                reusable_patch=False,
                integrity_errors=(apply_err,),
                replay_qualification=replay_qualification,
                promote_blocked_by_stage_two=promote_blocked_by_stage_two,
            )
        assert boundary_check is not None
        if not boundary_check.passed:
            err = f"Hard finalist boundary check failed: {boundary_check.reason}"
            return _build_audit_result(
                bundle_sha=bundle_sha,
                finding="invalid",
                rationale=err,
                reusable_patch=False,
                integrity_errors=(err,),
                boundary_check=boundary_check,
                replay_qualification=replay_qualification,
                promote_blocked_by_stage_two=promote_blocked_by_stage_two,
            )

    # Step 2: Fresh zero-reuse paired baseline-vs-candidate replays.
    effective_scorer: ReplayScorer = scorer if scorer is not None else JsonMetricReplayScorer()
    paired_results: list[PairedScenarioResult] = []
    baseline_invocations = 0
    candidate_invocations = 0
    invalid_replay_reasons: list[str] = []
    falsifiers_triggered: list[str] = []
    critical_slice_regressions: list[str] = []
    baseline_values: list[float] = []
    candidate_values: list[float] = []
    deltas: list[float] = []

    def _run_one_replay(
        scenario: ScenarioFixture,
        *,
        seed: int,
        role: Literal["baseline", "candidate"],
        apply_patch: bytes | None,
    ) -> ScenarioScore:
        nonlocal baseline_invocations, candidate_invocations
        if stop_event is not None and stop_event.is_set():
            raise ResearchAuditInfraError("Research replay cancelled")
        cmd = (
            (scenario.candidate_command or scenario.command)
            if role == "candidate"
            else (scenario.baseline_command or scenario.command)
        )
        role_extra_env = scenario.candidate_env if role == "candidate" else scenario.baseline_env
        try:
            with (
                sandbox.detached_checkout(request.base_oid) as checkout_dir,
                tempfile.TemporaryDirectory(prefix=f"fc-replay-{role}-home-") as tmp_home,
            ):
                if apply_patch is not None:
                    patch_err = _apply_patch_hardened(
                        checkout_dir, apply_patch, git_bin=sandbox.git_bin
                    )
                    if patch_err is not None:
                        return ScenarioScore(
                            scenario_id=scenario.scenario_id,
                            seed=seed,
                            slice_name=scenario.slice_name,
                            critical=scenario.critical,
                            ok=False,
                            error=patch_err,
                        )
                home_path = Path(tmp_home)
                raw_env = build_sanitized_env(
                    include_engine_python=sandbox.include_engine_python,
                    isolated_home=home_path,
                    extra_env={
                        "TMPDIR": str(home_path / "tmp"),
                        "FORGECRUISE_REPLAY_ROLE": role,
                        "FORGECRUISE_REPLAY_SCENARIO": scenario.scenario_id,
                        "FORGECRUISE_REPLAY_SEED": str(seed),
                        **dict(role_extra_env),
                    },
                )
                (home_path / "tmp").mkdir(mode=0o700, exist_ok=True)
                clean_env = strip_host_credentials_for_replay_env(raw_env)

                exec_req = VerifyExecutionRequest(
                    checkout_path=checkout_dir,
                    verify_cmd=cmd,
                    env=clean_env,
                    timeout_sec=scenario.timeout_sec,
                    stop_event=stop_event,
                    verify_context=None,
                    cache_dir=None,
                    isolated_home=home_path,
                    repo_root=None,
                    state_dir=None,
                    project_id=request.project_id,
                    verify_cache_dir=None,
                    changed_files_manifest=None,
                )
                if role == "baseline":
                    baseline_invocations += 1
                else:
                    candidate_invocations += 1
                exec_res = verify_executor.execute(exec_req)
                return effective_scorer.score(
                    scenario,
                    seed=seed,
                    role=role,
                    exec_result=exec_res,
                    checkout_path=checkout_dir,
                )
        except (WorkspaceError, OSError) as exc:
            raise ResearchAuditInfraError(
                f"Controller replay infrastructure failed on {role} scenario "
                f"{scenario.scenario_id!r} (seed={seed}): {exc}"
            ) from exc

    for scenario in evaluation_plan.scenarios:
        seeds = scenario.seeds if scenario.seeds else (0,)
        for seed in seeds:
            base_score = _run_one_replay(scenario, seed=seed, role="baseline", apply_patch=None)
            cand_score = _run_one_replay(
                scenario, seed=seed, role="candidate", apply_patch=patch_bytes
            )

            improvement: float | None = None
            if not base_score.ok or base_score.value is None or not math.isfinite(base_score.value):
                invalid_replay_reasons.append(
                    base_score.error
                    or f"Baseline scenario {scenario.scenario_id!r} (seed={seed}) failed"
                )
            elif (
                not cand_score.ok or cand_score.value is None or not math.isfinite(cand_score.value)
            ):
                invalid_replay_reasons.append(
                    cand_score.error
                    or f"Candidate scenario {scenario.scenario_id!r} (seed={seed}) failed"
                )
            else:
                raw_improvement = (
                    (cand_score.value - base_score.value)
                    if evaluation_plan.direction == "maximize"
                    else (base_score.value - cand_score.value)
                )
                if not math.isfinite(raw_improvement):
                    invalid_replay_reasons.append(
                        f"Paired delta overflowed finite float64 for scenario "
                        f"{scenario.scenario_id!r} (seed={seed})"
                    )
                else:
                    baseline_values.append(base_score.value)
                    candidate_values.append(cand_score.value)
                    improvement = raw_improvement
                    deltas.append(improvement)

                    if cand_score.falsifier_triggered:
                        falsifiers_triggered.append(
                            f"{scenario.scenario_id}[seed={seed}]: "
                            f"{cand_score.falsifier_reason or 'predeclared falsifier triggered'}"
                        )
                    if scenario.critical and improvement < -abs(
                        evaluation_plan.critical_slice_max_regression
                    ):
                        critical_slice_regressions.append(
                            f"{scenario.scenario_id}[slice={scenario.slice_name},seed={seed}]: "
                            f"regressed by {improvement:.6g} {evaluation_plan.unit}"
                        )

            paired_results.append(
                PairedScenarioResult(
                    scenario_id=scenario.scenario_id,
                    seed=seed,
                    slice_name=scenario.slice_name,
                    critical=scenario.critical,
                    baseline_score=base_score,
                    candidate_score=cand_score,
                    improvement=improvement,
                )
            )

    raw_baseline_mean = _safe_mean(baseline_values)
    raw_candidate_mean = _safe_mean(candidate_values)
    ci_tuple = _compute_confidence_interval(deltas)
    if raw_baseline_mean is None or raw_candidate_mean is None or ci_tuple is None:
        invalid_replay_reasons.append(
            "Aggregate replay metric or confidence interval overflowed finite float64 range"
        )
        baseline_mean = raw_baseline_mean if raw_baseline_mean is not None else 0.0
        candidate_mean = raw_candidate_mean if raw_candidate_mean is not None else 0.0
        effect, ci_low, ci_high = 0.0, 0.0, 0.0
    else:
        baseline_mean = raw_baseline_mean
        candidate_mean = raw_candidate_mean
        effect, ci_low, ci_high = ci_tuple

    if (
        not invalid_replay_reasons
        and evaluation_plan.falsifier_threshold is not None
        and effect <= evaluation_plan.falsifier_threshold
    ):
        falsifiers_triggered.append(
            f"Aggregate effect {effect:.6g} <= falsifier_threshold "
            f"{evaluation_plan.falsifier_threshold:.6g}"
        )

    metric_summary = ReplayMetricSummary(
        metric_name=evaluation_plan.metric_name,
        unit=evaluation_plan.unit,
        direction=evaluation_plan.direction,
        baseline_mean=baseline_mean,
        candidate_mean=candidate_mean,
        effect=effect,
        ci_low=ci_low,
        ci_high=ci_high,
        critical_slice_regressions=tuple(critical_slice_regressions),
        falsifiers_triggered=tuple(falsifiers_triggered),
        paired_results=tuple(paired_results),
        baseline_invocations=baseline_invocations,
        candidate_invocations=candidate_invocations,
    )

    # Step 3: Strict Verdict Precedence: invalid -> falsified -> inconclusive -> supported.
    if invalid_replay_reasons:
        return _build_audit_result(
            bundle_sha=bundle_sha,
            finding="invalid",
            rationale="Replay invalid: " + "; ".join(invalid_replay_reasons),
            reusable_patch=False,
            integrity_errors=invalid_replay_reasons,
            boundary_check=boundary_check,
            replay_qualification=replay_qualification,
            metric_summary=metric_summary,
            promote_blocked_by_stage_two=promote_blocked_by_stage_two,
        )

    if falsifiers_triggered or critical_slice_regressions:
        reasons = [*falsifiers_triggered, *critical_slice_regressions]
        return _build_audit_result(
            bundle_sha=bundle_sha,
            finding="falsified",
            rationale="Predeclared falsifier or critical redline triggered: " + "; ".join(reasons),
            reusable_patch=False,
            boundary_check=boundary_check,
            replay_qualification=replay_qualification,
            metric_summary=metric_summary,
            promote_blocked_by_stage_two=promote_blocked_by_stage_two,
        )

    effective_min_effect = (
        max(float(task.min_effect), float(evaluation_plan.min_effect))
        if isinstance(task, OptimizationTask)
        else float(evaluation_plan.min_effect)
    )
    if effective_min_effect > 0.0:
        meets_threshold = effect >= effective_min_effect and ci_low >= effective_min_effect
    else:
        meets_threshold = effect > 0.0 and ci_low >= 0.0

    if not meets_threshold:
        return _build_audit_result(
            bundle_sha=bundle_sha,
            finding="inconclusive",
            rationale=(
                f"Paired replay effect {effect:.6g} {evaluation_plan.unit} "
                f"(95% CI [{ci_low:.6g}, {ci_high:.6g}]) did not clear "
                f"min_effect={effective_min_effect:.6g}."
            ),
            reusable_patch=False,
            boundary_check=boundary_check,
            replay_qualification=replay_qualification,
            metric_summary=metric_summary,
            promote_blocked_by_stage_two=promote_blocked_by_stage_two,
        )

    reusable_patch = bool(
        patch_bytes is not None
        and boundary_check is not None
        and boundary_check.passed
        and not promote_blocked_by_stage_two
    )
    stage_two_note = (
        " (PROMOTE/reusable_patch blocked pending stage_two external attestation)"
        if promote_blocked_by_stage_two
        else ""
    )
    return _build_audit_result(
        bundle_sha=bundle_sha,
        finding="supported",
        rationale=(
            f"Confirmed zero-reuse paired improvement: {evaluation_plan.metric_name} "
            f"effect={effect:.6g} {evaluation_plan.unit} (95% CI [{ci_low:.6g}, {ci_high:.6g}], "
            f"baseline={baseline_mean:.6g}, candidate={candidate_mean:.6g}){stage_two_note}."
        ),
        reusable_patch=reusable_patch,
        boundary_check=boundary_check,
        replay_qualification=replay_qualification,
        metric_summary=metric_summary,
        promote_blocked_by_stage_two=promote_blocked_by_stage_two,
    )
