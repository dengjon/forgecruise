#!/usr/bin/env python3
"""Lightweight local multi-seat Council PR reviewer for ForgeCruise `protected_branches`.

Directly reuses existing `forgecruise` primitives (`ProjectConfig.is_protected_branch`,
`CodexRunner`, `AntigravityRunner`, `merge_and_dedupe_shard_findings`,
`enforce_evidence_requirement`, `validate_pr_body`, and `redact_text`) to produce
auditable Advisory merge-readiness evidence on a SHA-pinned detached checkout without
executing untrusted PR code locally.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from forgecruise.config import ConfigError, ProjectConfig, resolve_workspace  # noqa: E402
from forgecruise.hosts._common import (  # noqa: E402
    DEFAULT_GIT_TIMEOUT_SEC,
    build_host_subprocess_env,
    validate_commit_sha,
)
from forgecruise.hosts.github import DEFAULT_GH_TIMEOUT_SEC, FAILED_CHECK_CONCLUSIONS  # noqa: E402
from forgecruise.models import (  # noqa: E402
    FindingDisposition,
    FindingSeverity,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    SpecContract,
    SpecKind,
)
from forgecruise.pr_report import PrBodyValidationResult, validate_pr_body  # noqa: E402
from forgecruise.projections import redact_text  # noqa: E402
from forgecruise.review import (  # noqa: E402
    enforce_evidence_requirement,
    merge_and_dedupe_shard_findings,
)
from forgecruise.runners.antigravity import AntigravityRunner  # noqa: E402
from forgecruise.runners.codex import CodexRunner  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE_OR_GATE = 2
EXIT_STALE_HEAD = 3

MIN_SEATS = 1
MAX_SEATS = 5
DEFAULT_SEATS = 3

COMMENT_MARKER_PREFIX = "<!-- forgecruise-protected-review:sha="
COMMENT_MARKER_SUFFIX = " -->"

PR_VIEW_FIELDS = (
    "number,title,body,baseRefName,headRefName,baseRefOid,headRefOid,url,state,statusCheckRollup"
)
PR_FRESH_CHECK_FIELDS = "headRefOid,statusCheckRollup"

_GH_EXTRA_ENV_ALLOW: frozenset[str] = frozenset(
    {
        "GH_CONFIG_DIR",
        "GH_ENTERPRISE_TOKEN",
        "GH_HOST",
        "GH_REPO",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "NO_COLOR",
    }
)
_PASSED_CHECK_CONCLUSIONS: frozenset[str] = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_FAILED_STATUS_STATES: frozenset[str] = frozenset({"ERROR", "FAILURE"})
_PENDING_STATUS_STATES: frozenset[str] = frozenset({"PENDING", "EXPECTED"})
_PASSED_STATUS_STATES: frozenset[str] = frozenset({"SUCCESS"})

_MAX_PR_BODY_IN_PROMPT_CHARS = 16_000


class ReviewToolError(RuntimeError):
    """Operational error raised on Git, GitHub, or runner preflight failures."""

    def __init__(self, message: str, *, exit_code: int = EXIT_ERROR) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class StaleHeadError(ReviewToolError):
    """Raised when the PR head SHA advances before review completion or publication."""

    def __init__(self, message: str) -> None:
        super().__init__(message, exit_code=EXIT_STALE_HEAD)


class CouncilVerdict(StrEnum):
    """Advisory merge-readiness verdict aligned with `FindingSeverity.blocks_merge`."""

    DO_NOT_MERGE_RECOMMENDED = "DO_NOT_MERGE_RECOMMENDED"
    INCOMPLETE = "INCOMPLETE"
    READY_TO_MERGE = "READY_TO_MERGE"


@dataclass(frozen=True)
class SeatCharter:
    """Orthogonal blind reviewer charter."""

    seat_id: str
    label: str
    focus: str


SEAT_CATALOG: tuple[SeatCharter, ...] = (
    SeatCharter(
        seat_id="correctness",
        label="Correctness & Concurrency",
        focus=(
            "Audit functional bugs, edge cases, state/locking races, silent failures, "
            "exception handling, resource cleanup, and contract mismatches."
        ),
    ),
    SeatCharter(
        seat_id="security_invariants",
        label="Security & AGENTS.md Invariants",
        focus=(
            "Audit the 6 AGENTS.md core invariants (`-c core.hooksPath=/dev/null` on all git "
            "subprocesses, symlink/path boundaries, sanitized subprocess env scrubbing, "
            "read-only FastAPI/SSE endpoints, epistemic reviewer isolation with zero lessons, "
            "and clean tool-repo hygiene) plus command/path/markdown injection and secret safety."
        ),
    ),
    SeatCharter(
        seat_id="tests_regression",
        label="Tests, Regression & Rollback",
        focus=(
            "Audit missing regression and failure-path tests, test flakiness or nondeterminism, "
            "hot-path performance budgets, and rollback safety."
        ),
    ),
    SeatCharter(
        seat_id="api_compatibility",
        label="API, CLI & Schema Compatibility",
        focus=(
            "Audit CLI flags/exit codes, FastAPI routes, OpenAPI/TypeScript schema sync, "
            "SQLite WAL schema, `fc/state` handoff envelopes, and config schema compatibility."
        ),
    ),
    SeatCharter(
        seat_id="maintainability_scope",
        label="Maintainability & Scope Discipline",
        focus=(
            "Audit diff scope discipline against the PR goal, unintended side effects, "
            "dead or duplicated code, and clarity/maintainability."
        ),
    ),
)


@dataclass(frozen=True)
class PullRequestMetadata:
    """Metadata fetched via `gh pr view`."""

    number: int
    title: str
    body: str
    base_ref_name: str
    head_ref_name: str
    base_ref_oid: str
    head_ref_oid: str
    url: str
    state: str
    status_check_rollup: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class CheckRollupSummary:
    """Deterministic evaluation of GitHub CI checks (`ci.yml` and `pr-description.yml`)."""

    status: Literal["passed", "failed", "incomplete"]
    summary: str
    failed_checks: list[str] = field(default_factory=list)
    pending_checks: list[str] = field(default_factory=list)
    missing_expected: list[str] = field(default_factory=list)
    passed_checks: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class HygieneCheckResult:
    """Deterministic `AGENTS.md` path-hygiene evaluation."""

    violations: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class SeatRunResult:
    """Outcome of a single blind Council reviewer seat."""

    seat_index: int
    charter: SeatCharter
    runner_name: str
    status: Literal["ok", "error"]
    duration_ms: int
    review_result: ReviewResult | None = None
    error: str | None = None


@dataclass(frozen=True)
class CouncilReportData:
    """All deterministic evidence and Council findings used to render the PR report."""

    pr: PullRequestMetadata
    reviewed_base_sha: str
    reviewed_head_sha: str
    changed_files: list[str]
    expected_seats: int
    seat_results: list[SeatRunResult]
    findings: list[ReviewFinding]
    ci_summary: CheckRollupSummary
    pr_body_validation: PrBodyValidationResult
    hygiene: HygieneCheckResult
    read_only_violation: bool
    read_only_detail: str
    verdict: CouncilVerdict
    verdict_reasons: list[str]


@dataclass(frozen=True)
class CommentUpsertResult:
    """Outcome of publishing or updating the SHA-keyed PR comment."""

    action: Literal["created", "updated"]
    author: str
    comment_id: int | None = None


class ReviewRunnerProtocol(Protocol):
    """Minimal read-only review runner interface satisfied by `CodexRunner`/`AntigravityRunner`."""

    def run_review(self, request: ReviewRequest) -> ReviewResult: ...


SubprocessRunFn = Callable[..., subprocess.CompletedProcess[str]]
RunnerFactoryFn = Callable[[str, str, int], ReviewRunnerProtocol]


def comment_marker_for_sha(head_sha: str) -> str:
    """Return the hidden HTML comment marker keyed by the reviewed commit SHA."""
    return f"{COMMENT_MARKER_PREFIX}{head_sha}{COMMENT_MARKER_SUFFIX}"


def normalize_repo_path(path: str) -> str:
    """Normalize a repository-relative path without stripping leading dots on dotfiles."""
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def load_trusted_project_config(repo_root: Path) -> ProjectConfig:
    """Load trusted host/control-plane `ProjectConfig`, falling back to defaults.

    NEVER inspects or loads configuration from an untrusted PR checkout.
    """
    try:
        ctx = resolve_workspace(repo_root)
        return ctx.config
    except ConfigError:
        return ProjectConfig()


def _default_subprocess_run(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    input: str | None = None,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        cwd=cwd,
        env=env,
        input=input,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def run_git(
    args: Sequence[str],
    *,
    cwd: Path,
    git_bin: str = "git",
    run_fn: SubprocessRunFn = _default_subprocess_run,
    timeout_sec: int = DEFAULT_GIT_TIMEOUT_SEC,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a `git` subprocess with `-c core.hooksPath=/dev/null` and sanitized host env."""
    argv = [git_bin, "-c", "core.hooksPath=/dev/null", *args]
    env = build_host_subprocess_env(allow_ssh=True)
    try:
        proc = run_fn(argv, cwd=cwd, env=env, timeout=timeout_sec)
    except subprocess.TimeoutExpired as exc:
        raise ReviewToolError(
            f"git command timed out after {timeout_sec}s: git {' '.join(args)}"
        ) from exc
    except OSError as exc:
        raise ReviewToolError(f"Failed to execute git: {redact_text(str(exc))}") from exc
    if check and proc.returncode != 0:
        detail = redact_text(
            proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        )
        raise ReviewToolError(f"git {' '.join(args)} failed: {detail}")
    return proc


def run_gh(
    args: Sequence[str],
    *,
    cwd: Path,
    gh_bin: str = "gh",
    run_fn: SubprocessRunFn = _default_subprocess_run,
    stdin_text: str | None = None,
    timeout_sec: int = DEFAULT_GH_TIMEOUT_SEC,
) -> subprocess.CompletedProcess[str]:
    """Run a `gh` subprocess with a sanitized host environment."""
    argv = [gh_bin, *args]
    env = build_host_subprocess_env(extra_allow=_GH_EXTRA_ENV_ALLOW)
    try:
        if stdin_text is not None:
            proc = run_fn(argv, cwd=cwd, env=env, input=stdin_text, timeout=timeout_sec)
        else:
            proc = run_fn(argv, cwd=cwd, env=env, timeout=timeout_sec)
    except subprocess.TimeoutExpired as exc:
        raise ReviewToolError(
            f"gh command timed out after {timeout_sec}s: gh {' '.join(args)}"
        ) from exc
    except OSError as exc:
        raise ReviewToolError(f"Failed to execute gh: {redact_text(str(exc))}") from exc
    if proc.returncode != 0:
        detail = redact_text(
            proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        )
        raise ReviewToolError(f"gh {' '.join(args)} failed: {detail}")
    return proc


def resolve_repo_root(
    cwd: Path,
    *,
    git_bin: str = "git",
    run_fn: SubprocessRunFn = _default_subprocess_run,
) -> Path:
    """Resolve the caller's Git repository root via `git rev-parse --show-toplevel`."""
    proc = run_git(["rev-parse", "--show-toplevel"], cwd=cwd, git_bin=git_bin, run_fn=run_fn)
    top = proc.stdout.strip()
    if not top:
        raise ReviewToolError("Could not resolve Git repository root from current directory.")
    return Path(top).resolve()


def _validate_sha_or_error(raw_sha: Any, *, field_name: str) -> str:
    text = str(raw_sha or "").strip()
    try:
        return validate_commit_sha(text)
    except Exception as exc:
        raise ReviewToolError(f"Invalid {field_name} from gh pr view: {text!r}") from exc


def fetch_pr_metadata(
    pr_number: int,
    *,
    repo_root: Path,
    gh_bin: str = "gh",
    run_fn: SubprocessRunFn = _default_subprocess_run,
) -> PullRequestMetadata:
    """Fetch PR metadata via `gh pr view`."""
    proc = run_gh(
        ["pr", "view", str(pr_number), "--json", PR_VIEW_FIELDS],
        cwd=repo_root,
        gh_bin=gh_bin,
        run_fn=run_fn,
    )
    try:
        payload: Any = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ReviewToolError(f"Invalid JSON from gh pr view: {exc}") from exc
    if not isinstance(payload, dict):
        raise ReviewToolError("Expected JSON object from gh pr view")

    base_ref_name = str(payload.get("baseRefName") or "").strip()
    head_ref_name = str(payload.get("headRefName") or "").strip()
    if not base_ref_name:
        raise ReviewToolError(f"PR #{pr_number} metadata missing baseRefName")

    head_ref_oid = _validate_sha_or_error(payload.get("headRefOid"), field_name="headRefOid")
    raw_base_oid = str(payload.get("baseRefOid") or "").strip()
    base_ref_oid = (
        _validate_sha_or_error(raw_base_oid, field_name="baseRefOid") if raw_base_oid else ""
    )

    raw_checks = payload.get("statusCheckRollup")
    checks = (
        [item for item in raw_checks if isinstance(item, dict)]
        if isinstance(raw_checks, list)
        else []
    )
    return PullRequestMetadata(
        number=int(payload.get("number") or pr_number),
        title=str(payload.get("title") or "").strip(),
        body=str(payload.get("body") or ""),
        base_ref_name=base_ref_name,
        head_ref_name=head_ref_name,
        base_ref_oid=base_ref_oid,
        head_ref_oid=head_ref_oid,
        url=str(payload.get("url") or "").strip(),
        state=str(payload.get("state") or "").strip(),
        status_check_rollup=checks,
    )


def fetch_fresh_head_and_checks(
    pr_number: int,
    *,
    repo_root: Path,
    gh_bin: str = "gh",
    run_fn: SubprocessRunFn = _default_subprocess_run,
) -> tuple[str, list[dict[str, Any]]]:
    """Re-query fresh `headRefOid` and `statusCheckRollup` immediately before verdict/publish."""
    proc = run_gh(
        ["pr", "view", str(pr_number), "--json", PR_FRESH_CHECK_FIELDS],
        cwd=repo_root,
        gh_bin=gh_bin,
        run_fn=run_fn,
    )
    try:
        payload: Any = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ReviewToolError(f"Invalid JSON from fresh gh pr view: {exc}") from exc
    if not isinstance(payload, dict):
        raise ReviewToolError("Expected JSON object from fresh gh pr view")

    head_ref_oid = _validate_sha_or_error(payload.get("headRefOid"), field_name="headRefOid")
    raw_checks = payload.get("statusCheckRollup")
    checks = (
        [item for item in raw_checks if isinstance(item, dict)]
        if isinstance(raw_checks, list)
        else []
    )
    return head_ref_oid, checks


def detect_available_runners(
    which_fn: Callable[[str], str | None] = shutil.which,
) -> list[tuple[str, str]]:
    """Auto-detect installed headless reviewer CLIs (`codex`, `agy`)."""
    available: list[tuple[str, str]] = []
    codex_bin = which_fn("codex")
    if codex_bin:
        available.append(("codex", codex_bin))
    agy_bin = which_fn("agy")
    if agy_bin:
        available.append(("antigravity", agy_bin))
    return available


def default_runner_factory(
    runner_name: str, bin_path: str, timeout_sec: int
) -> ReviewRunnerProtocol:
    """Instantiate an existing read-only `CodexRunner` or `AntigravityRunner`."""
    if runner_name == "codex":
        return CodexRunner(codex_bin=bin_path, review_timeout_sec=timeout_sec)
    if runner_name == "antigravity":
        return AntigravityRunner(agy_bin=bin_path, review_timeout_sec=timeout_sec)
    raise ReviewToolError(f"Unsupported runner {runner_name!r}", exit_code=EXIT_USAGE_OR_GATE)


def _match_expected_workflow(item: dict[str, Any]) -> str | None:
    name = str(item.get("name") or item.get("context") or "").strip().lower()
    workflow = str(item.get("workflowName") or "").strip().lower()
    url = str(item.get("detailsUrl") or item.get("targetUrl") or "").strip().lower()

    if (
        workflow == "ci"
        or name in {"backend, web console & repository hygiene", "verify", "ci"}
        or "ci.yml" in url
    ):
        return "ci.yml"
    if (
        workflow == "pr description"
        or name in {"validate pr description sections", "pr description", "pr-description"}
        or "pr-description.yml" in url
    ):
        return "pr-description.yml"
    return None


def evaluate_status_checks(items: Sequence[dict[str, Any]]) -> CheckRollupSummary:
    """Evaluate fresh `statusCheckRollup` entries against `ci.yml` and `pr-description.yml`."""
    if not items:
        return CheckRollupSummary(
            status="incomplete",
            summary="No CI status checks reported yet.",
            missing_expected=["ci.yml", "pr-description.yml"],
        )

    failed: list[str] = []
    pending: list[str] = []
    passed: list[str] = []
    expected_passed: set[str] = set()

    for item in items:
        if not isinstance(item, dict):
            continue
        label = str(item.get("name") or item.get("context") or "check").strip() or "check"
        status = str(item.get("status") or "").strip().upper()
        state = str(item.get("state") or "").strip().upper()
        conclusion = str(item.get("conclusion") or "").strip().upper()
        expected_key = _match_expected_workflow(item)

        if conclusion in FAILED_CHECK_CONCLUSIONS or state in _FAILED_STATUS_STATES:
            failed.append(label)
            continue

        is_pending = (
            (status and status != "COMPLETED")
            or state in _PENDING_STATUS_STATES
            or (state and state not in _PASSED_STATUS_STATES)
            or (conclusion and conclusion not in _PASSED_CHECK_CONCLUSIONS)
            or (status == "COMPLETED" and not conclusion and not state)
            or (not status and not conclusion and not state)
        )
        if is_pending:
            pending.append(label)
            continue

        passed.append(label)
        if expected_key is not None and (conclusion == "SUCCESS" or state == "SUCCESS"):
            expected_passed.add(expected_key)

    missing_expected = [wf for wf in ("ci.yml", "pr-description.yml") if wf not in expected_passed]

    if failed:
        return CheckRollupSummary(
            status="failed",
            summary=f"Failed checks: {', '.join(failed)}",
            failed_checks=failed,
            pending_checks=pending,
            missing_expected=missing_expected,
            passed_checks=passed,
        )
    if pending:
        return CheckRollupSummary(
            status="incomplete",
            summary=f"Pending checks: {', '.join(pending)}",
            pending_checks=pending,
            missing_expected=missing_expected,
            passed_checks=passed,
        )
    if missing_expected:
        return CheckRollupSummary(
            status="incomplete",
            summary=f"Missing required passing CI workflow(s): {', '.join(missing_expected)}",
            missing_expected=missing_expected,
            passed_checks=passed,
        )
    return CheckRollupSummary(
        status="passed",
        summary=f"{len(passed)} check(s) passed (ci.yml and pr-description.yml green).",
        passed_checks=passed,
    )


def run_hygiene_checks(changed_files: Sequence[str]) -> HygieneCheckResult:
    """Run deterministic `AGENTS.md` repository-hygiene checks on changed PR paths."""
    normalized = [normalize_repo_path(path) for path in changed_files if path.strip()]
    normalized_set = set(normalized)

    violations: list[str] = []
    warnings: list[str] = []
    touches_api = False

    for path in normalized:
        lower = path.lower()
        if path == ".forgecruise/config.yaml":
            violations.append(f"Forbidden instance config committed in tool repo: `{path}`.")
        if path == ".forgecruise/state" or path.startswith(".forgecruise/state/"):
            violations.append(f"Forbidden runtime state file committed: `{path}`.")
        if path == "specs" or path.startswith("specs/"):
            violations.append(f"Forbidden operational spec path committed: `{path}`.")
        if lower.endswith((".pem", ".key")):
            violations.append(f"Forbidden key/certificate material committed: `{path}`.")
        if path.startswith("forgecruise/api/"):
            touches_api = True

    if touches_api and "web/src/api/schema.d.ts" not in normalized_set:
        warnings.append(
            "Files under `forgecruise/api/` changed without updating `web/src/api/schema.d.ts` "
            "(verify whether OpenAPI schema regeneration is required)."
        )

    return HygieneCheckResult(violations=violations, warnings=warnings)


def build_seat_spec(pr: PullRequestMetadata, charter: SeatCharter) -> SpecContract:
    """Build an in-memory `SpecContract` encoding one blind seat's charter (zero lessons)."""
    bounded_body = pr.body.strip()
    if len(bounded_body) > _MAX_PR_BODY_IN_PROMPT_CHARS:
        bounded_body = bounded_body[:_MAX_PR_BODY_IN_PROMPT_CHARS].rstrip() + "\n... [truncated]"

    pr_title = pr.title.strip() or f"Pull Request #{pr.number}"
    body_markdown = "\n".join(
        [
            f"## Council Seat Charter: `{charter.seat_id}` — {charter.label}",
            charter.focus,
            "",
            "## Review Constraints",
            "- Inspect the read-only worktree and unified diff strictly through this seat's "
            "charter lens.",
            "- Do NOT modify any file in the worktree.",
            "- Anchor every `blocker` or `major` finding with concrete `file_path`, `line`, and "
            "`evidence_trace`.",
            "- Return `findings: []` if there are no genuine defects within this seat's charter.",
            "",
            "## Target Pull Request Context",
            f"- PR: #{pr.number} — {pr_title}",
            f"- Base branch: `{pr.base_ref_name}` (`{pr.base_ref_oid or 'unknown'}`)",
            f"- Head branch: `{pr.head_ref_name}` (`{pr.head_ref_oid}`)",
            "",
            "### PR Description",
            bounded_body or "(empty)",
        ]
    )
    return SpecContract(
        id=f"PR-{pr.number:03d}",
        title=f"PR #{pr.number} [{charter.seat_id}]: {pr_title}",
        kind=SpecKind.FEAT,
        target_branch=pr.base_ref_name,
        body_markdown=body_markdown,
    )


def execute_council_seats(
    *,
    pr: PullRequestMetadata,
    worktree_path: Path,
    base_sha: str,
    diff_text: str,
    changed_files: list[str],
    charters: Sequence[SeatCharter],
    available_runners: Sequence[tuple[str, str]],
    review_timeout_sec: int,
    runner_factory: RunnerFactoryFn = default_runner_factory,
) -> list[SeatRunResult]:
    """Run all selected Council seats concurrently with zero cross-seat communication."""

    def _run_one(idx: int, charter: SeatCharter) -> SeatRunResult:
        runner_name, bin_path = available_runners[idx % len(available_runners)]
        start = time.monotonic()
        try:
            runner = runner_factory(runner_name, bin_path, review_timeout_sec)
            request = ReviewRequest(
                run_id=f"pr-{pr.number}-seat-{idx + 1}-{charter.seat_id}",
                spec=build_seat_spec(pr, charter),
                worktree_path=worktree_path,
                base_sha=base_sha,
                head_sha=pr.head_ref_oid,
                round_num=0,
                diff_text=diff_text,
                changed_files=list(changed_files),
                review_mode=ReviewMode.FULL,
                timeout_sec=review_timeout_sec,
            )
            result = runner.run_review(request)
            elapsed_ms = result.duration_ms or int((time.monotonic() - start) * 1000)
            return SeatRunResult(
                seat_index=idx + 1,
                charter=charter,
                runner_name=runner_name,
                status="ok",
                duration_ms=elapsed_ms,
                review_result=result,
            )
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - start) * 1000)
            return SeatRunResult(
                seat_index=idx + 1,
                charter=charter,
                runner_name=runner_name,
                status="error",
                duration_ms=elapsed_ms,
                error=redact_text(str(exc)) or type(exc).__name__,
            )

    with ThreadPoolExecutor(max_workers=len(charters)) as pool:
        futures = [pool.submit(_run_one, idx, charter) for idx, charter in enumerate(charters)]
        results = [future.result() for future in futures]
    results.sort(key=lambda item: item.seat_index)
    return results


def compute_verdict(
    *,
    findings: Sequence[ReviewFinding],
    seat_results: Sequence[SeatRunResult],
    expected_seats: int,
    ci_summary: CheckRollupSummary,
    pr_body_validation: PrBodyValidationResult,
    hygiene: HygieneCheckResult,
    read_only_violation: bool,
) -> tuple[CouncilVerdict, list[str]]:
    """Compute honest Advisory verdict aligned with `FindingSeverity.blocks_merge`."""
    active_blocking = [
        item
        for item in findings
        if item.disposition == FindingDisposition.ACTIVE and item.severity.blocks_merge
    ]

    blocking_reasons: list[str] = []
    if active_blocking:
        blocker_n = sum(1 for f in active_blocking if f.severity == FindingSeverity.BLOCKER)
        major_n = sum(1 for f in active_blocking if f.severity == FindingSeverity.MAJOR)
        blocking_reasons.append(
            f"{len(active_blocking)} active merge-blocking finding(s) "
            f"({blocker_n} blocker, {major_n} major)."
        )
    if ci_summary.status == "failed":
        blocking_reasons.append(f"GitHub CI failed: {ci_summary.summary}")
    if not pr_body_validation.ok:
        blocking_reasons.append(
            f"PR description validation failed ({len(pr_body_validation.errors)} error(s))."
        )
    if read_only_violation:
        blocking_reasons.append(
            "Read-only integrity violation: worktree status changed during seat execution."
        )
    if hygiene.violations:
        blocking_reasons.append(
            f"Repository hygiene violation(s) detected ({len(hygiene.violations)})."
        )

    if blocking_reasons:
        return CouncilVerdict.DO_NOT_MERGE_RECOMMENDED, blocking_reasons

    incomplete_reasons: list[str] = []
    failed_seats = [seat for seat in seat_results if seat.status != "ok"]
    if failed_seats:
        names = ", ".join(seat.charter.seat_id for seat in failed_seats)
        incomplete_reasons.append(
            f"{len(failed_seats)} of {expected_seats} Council seat(s) failed: {names}."
        )
    elif len(seat_results) != expected_seats:
        incomplete_reasons.append(
            f"Expected {expected_seats} Council seat(s), executed {len(seat_results)}."
        )
    if ci_summary.status != "passed":
        incomplete_reasons.append(f"GitHub CI incomplete: {ci_summary.summary}")
    if hygiene.warnings:
        incomplete_reasons.extend(hygiene.warnings)

    if incomplete_reasons:
        return CouncilVerdict.INCOMPLETE, incomplete_reasons

    return CouncilVerdict.READY_TO_MERGE, [
        f"All {expected_seats} blind Council seats succeeded with 0 active blocker/major findings, "
        "expected CI checks passed, PR description is valid, and hygiene/read-only checks passed."
    ]


def _escape_md_cell(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\n", " ").replace("|", "\\|").strip()


def _format_finding_location(finding: ReviewFinding) -> str:
    if finding.file_path and finding.line is not None:
        return f"`{finding.file_path}:{finding.line}`"
    if finding.file_path:
        return f"`{finding.file_path}`"
    return "(general)"


def render_report(data: CouncilReportData) -> str:
    """Render redacted Advisory Markdown report with SHA-keyed hidden marker."""
    marker = comment_marker_for_sha(data.reviewed_head_sha)
    active_blocking = [
        f
        for f in data.findings
        if f.disposition == FindingDisposition.ACTIVE and f.severity.blocks_merge
    ]
    non_blocking = [f for f in data.findings if f not in active_blocking]
    succeeded_seats = sum(1 for seat in data.seat_results if seat.status == "ok")

    lines: list[str] = [
        marker,
        "## Protected Branch Council Review (Advisory)",
        "",
        f"**Verdict:** `{data.verdict.value}`",
        "",
        f"- **PR:** #{data.pr.number} — {data.pr.title or '(untitled)'}",
        f"- **Target Branch:** `{data.pr.base_ref_name}` (protected)",
        f"- **Reviewed Commit:** `{data.reviewed_head_sha}` (base `{data.reviewed_base_sha}`)",
        f"- **Changed Files:** {len(data.changed_files)}",
        f"- **Council Seats:** {succeeded_seats}/{data.expected_seats} succeeded",
        "- **Mode:** Advisory (local multi-seat read-only review; zero local PR code execution)",
        "",
        "### Verdict Rationale",
    ]
    for reason in data.verdict_reasons:
        lines.append(f"- {reason}")

    ci_badge = {"passed": "PASS", "failed": "FAIL", "incomplete": "INCOMPLETE"}[
        data.ci_summary.status
    ]
    pr_body_badge = "PASS" if data.pr_body_validation.ok else "FAIL"
    pr_body_detail = (
        "All required PR description sections validated."
        if data.pr_body_validation.ok
        else "; ".join(data.pr_body_validation.errors)
    )
    if data.hygiene.violations:
        hygiene_badge = "FAIL"
        hygiene_detail = "; ".join(data.hygiene.violations + data.hygiene.warnings)
    elif data.hygiene.warnings:
        hygiene_badge = "WARN"
        hygiene_detail = "; ".join(data.hygiene.warnings)
    else:
        hygiene_badge = "PASS"
        hygiene_detail = "No forbidden paths or API/schema sync warnings."

    ro_badge = "FAIL" if data.read_only_violation else "PASS"
    ro_detail = (
        data.read_only_detail
        if data.read_only_violation
        else "Worktree status unchanged before and after seat execution."
    )

    lines.extend(
        [
            "",
            "### Deterministic Evidence Gates",
            "| Gate | Status | Details |",
            "| --- | --- | --- |",
            f"| GitHub CI (`ci.yml`, `pr-description.yml`) | `{ci_badge}` | "
            f"{_escape_md_cell(data.ci_summary.summary)} |",
            f"| PR Description (`validate_pr_body`) | `{pr_body_badge}` | "
            f"{_escape_md_cell(pr_body_detail)} |",
            f"| Repository Hygiene (`AGENTS.md`) | `{hygiene_badge}` | "
            f"{_escape_md_cell(hygiene_detail)} |",
            f"| Read-Only Worktree Integrity | `{ro_badge}` | {_escape_md_cell(ro_detail)} |",
            "",
            "### Council Seat Summary",
            "| Seat | Charter | Runner | Status | Findings | Duration | Notes |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
    )

    for seat in data.seat_results:
        findings_count = len(seat.review_result.findings) if seat.review_result else 0
        duration_str = f"{seat.duration_ms / 1000:.1f}s"
        note = seat.error or (seat.review_result.summary if seat.review_result else "")
        lines.append(
            f"| {seat.seat_index} | `{seat.charter.seat_id}` | `{seat.runner_name}` | "
            f"`{seat.status}` | {findings_count} | {duration_str} | {_escape_md_cell(note)} |"
        )

    lines.extend(["", "### Deduplicated Findings"])
    if not data.findings:
        lines.append("No findings reported.")
    else:
        if active_blocking:
            lines.append("")
            lines.append(f"#### Blocking Findings ({len(active_blocking)})")
            for finding in active_blocking:
                loc = _format_finding_location(finding)
                lines.append(
                    f"- **[{finding.severity.value.upper()}]** `{finding.category}` {loc} — "
                    f"**{finding.title}**"
                )
                if finding.detail.strip():
                    lines.append(f"  - Detail: {finding.detail.strip()}")
                if finding.evidence_trace.strip():
                    lines.append(f"  - Evidence: `{finding.evidence_trace.strip()}`")
        if non_blocking:
            lines.append("")
            lines.append(f"#### Non-Blocking / Downgraded Notes ({len(non_blocking)})")
            for finding in non_blocking:
                loc = _format_finding_location(finding)
                orig = (
                    f" (downgraded from `{finding.original_severity.value}`)"
                    if finding.original_severity is not None
                    and finding.original_severity != finding.severity
                    else ""
                )
                lines.append(
                    f"- **[{finding.severity.value.upper()}]**{orig} `{finding.category}` {loc} — "
                    f"**{finding.title}**"
                )
                if finding.detail.strip():
                    lines.append(f"  - Detail: {finding.detail.strip()}")
                if finding.disposition_reason.strip():
                    lines.append(f"  - Disposition: {finding.disposition_reason.strip()}")

    lines.append("")
    return redact_text("\n".join(lines))


def parse_paginated_json_arrays(raw: str) -> list[dict[str, Any]]:
    """Safely parse `gh api --paginate` concatenated JSON arrays via `JSONDecoder.raw_decode`."""
    decoder = json.JSONDecoder()
    items: list[dict[str, Any]] = []
    pos = 0
    length = len(raw)
    while pos < length:
        while pos < length and raw[pos].isspace():
            pos += 1
        if pos >= length:
            break
        try:
            chunk, next_pos = decoder.raw_decode(raw, pos)
        except json.JSONDecodeError as exc:
            raise ReviewToolError(f"Invalid JSON from gh api --paginate: {exc}") from exc
        pos = next_pos
        if isinstance(chunk, list):
            items.extend(entry for entry in chunk if isinstance(entry, dict))
        elif isinstance(chunk, dict):
            items.append(chunk)
        else:
            raise ReviewToolError("Unexpected non-array/object JSON chunk from gh api --paginate")
    return items


def upsert_pr_comment(
    *,
    pr_number: int,
    head_sha: str,
    body: str,
    repo_root: Path,
    gh_bin: str = "gh",
    run_fn: SubprocessRunFn = _default_subprocess_run,
) -> CommentUpsertResult:
    """Idempotently publish or update an author-owned PR comment matching the SHA marker."""
    scrubbed_body = redact_text(body)
    marker = comment_marker_for_sha(head_sha)

    user_proc = run_gh(
        ["api", "user", "--jq", ".login"], cwd=repo_root, gh_bin=gh_bin, run_fn=run_fn
    )
    auth_login = user_proc.stdout.strip()
    if not auth_login:
        raise ReviewToolError("Could not determine authenticated GitHub login from `gh api user`.")

    list_proc = run_gh(
        ["api", "--paginate", f"repos/{{owner}}/{{repo}}/issues/{pr_number}/comments"],
        cwd=repo_root,
        gh_bin=gh_bin,
        run_fn=run_fn,
    )
    comments = parse_paginated_json_arrays(list_proc.stdout)

    matching_comment_id: int | None = None
    for comment in comments:
        cid = comment.get("id")
        if not isinstance(cid, int) or isinstance(cid, bool):
            continue
        user = comment.get("user")
        comment_login = str(user.get("login") or "").strip() if isinstance(user, dict) else ""
        comment_body = str(comment.get("body") or "")
        if comment_login.lower() == auth_login.lower() and marker in comment_body:
            matching_comment_id = cid

    payload = json.dumps({"body": scrubbed_body}, ensure_ascii=False)
    if matching_comment_id is not None:
        run_gh(
            [
                "api",
                "--method",
                "PATCH",
                f"repos/{{owner}}/{{repo}}/issues/comments/{matching_comment_id}",
                "--input",
                "-",
            ],
            cwd=repo_root,
            gh_bin=gh_bin,
            run_fn=run_fn,
            stdin_text=payload,
        )
        return CommentUpsertResult(
            action="updated",
            author=auth_login,
            comment_id=matching_comment_id,
        )

    post_proc = run_gh(
        [
            "api",
            "--method",
            "POST",
            f"repos/{{owner}}/{{repo}}/issues/{pr_number}/comments",
            "--input",
            "-",
        ],
        cwd=repo_root,
        gh_bin=gh_bin,
        run_fn=run_fn,
        stdin_text=payload,
    )
    created_id: int | None = None
    if post_proc.stdout.strip():
        try:
            created_obj: Any = json.loads(post_proc.stdout)
            if isinstance(created_obj, dict) and isinstance(created_obj.get("id"), int):
                created_id = created_obj["id"]
        except json.JSONDecodeError:
            created_id = None
    return CommentUpsertResult(action="created", author=auth_login, comment_id=created_id)


def _fetch_pinned_refs(
    *,
    pr: PullRequestMetadata,
    repo_root: Path,
    git_bin: str,
    run_fn: SubprocessRunFn,
) -> str:
    """Fetch PR head and base refs with hooks disabled; return verified base SHA."""
    run_git(
        ["fetch", "--no-tags", "origin", f"pull/{pr.number}/head"],
        cwd=repo_root,
        git_bin=git_bin,
        run_fn=run_fn,
    )

    if pr.base_ref_oid:
        base_fetch = run_git(
            ["fetch", "--no-tags", "origin", pr.base_ref_oid],
            cwd=repo_root,
            git_bin=git_bin,
            run_fn=run_fn,
            check=False,
        )
        if base_fetch.returncode != 0:
            run_git(
                ["fetch", "--no-tags", "origin", pr.base_ref_name],
                cwd=repo_root,
                git_bin=git_bin,
                run_fn=run_fn,
            )
        verify_base = run_git(
            ["rev-parse", "--verify", f"{pr.base_ref_oid}^{{commit}}"],
            cwd=repo_root,
            git_bin=git_bin,
            run_fn=run_fn,
            check=False,
        )
        if verify_base.returncode == 0 and verify_base.stdout.strip():
            return verify_base.stdout.strip()
        fallback = run_git(
            ["rev-parse", "--verify", "FETCH_HEAD^{commit}"],
            cwd=repo_root,
            git_bin=git_bin,
            run_fn=run_fn,
        )
        return fallback.stdout.strip()

    run_git(
        ["fetch", "--no-tags", "origin", pr.base_ref_name],
        cwd=repo_root,
        git_bin=git_bin,
        run_fn=run_fn,
    )
    resolved = run_git(
        ["rev-parse", "--verify", "FETCH_HEAD^{commit}"],
        cwd=repo_root,
        git_bin=git_bin,
        run_fn=run_fn,
    )
    return resolved.stdout.strip()


def run_protected_branch_review(
    *,
    pr_number: int,
    seats: int = DEFAULT_SEATS,
    dry_run: bool = False,
    cwd: Path | None = None,
    project_config: ProjectConfig | None = None,
    run_fn: SubprocessRunFn = _default_subprocess_run,
    which_fn: Callable[[str], str | None] = shutil.which,
    runner_factory: RunnerFactoryFn = default_runner_factory,
) -> tuple[int, str]:
    """Execute the full local multi-seat Council review flow and return `(exit_code, output)`."""
    if not (MIN_SEATS <= seats <= MAX_SEATS):
        raise ReviewToolError(
            f"--seats must be between {MIN_SEATS} and {MAX_SEATS}, got {seats}",
            exit_code=EXIT_USAGE_OR_GATE,
        )

    git_bin = which_fn("git")
    if not git_bin:
        raise ReviewToolError(
            "`git` CLI is required but not found on PATH.", exit_code=EXIT_USAGE_OR_GATE
        )
    gh_bin = which_fn("gh")
    if not gh_bin:
        raise ReviewToolError(
            "`gh` CLI is required but not found on PATH.", exit_code=EXIT_USAGE_OR_GATE
        )

    start_dir = (cwd or Path.cwd()).resolve()
    repo_root = resolve_repo_root(start_dir, git_bin=git_bin, run_fn=run_fn)
    trusted_config = (
        project_config if project_config is not None else load_trusted_project_config(repo_root)
    )

    pr = fetch_pr_metadata(pr_number, repo_root=repo_root, gh_bin=gh_bin, run_fn=run_fn)
    if not trusted_config.is_protected_branch(pr.base_ref_name):
        patterns = ", ".join(trusted_config.protected_branches)
        raise ReviewToolError(
            f"PR #{pr.number} targets `{pr.base_ref_name}`, which is not in protected_branches "
            f"({patterns}). Refusing to run protected-branch Council review.",
            exit_code=EXIT_USAGE_OR_GATE,
        )

    available_runners = detect_available_runners(which_fn=which_fn)
    if not available_runners:
        raise ReviewToolError(
            "No supported reviewer CLI found on PATH (install `codex` and/or `agy`).",
            exit_code=EXIT_USAGE_OR_GATE,
        )

    selected_charters = SEAT_CATALOG[:seats]
    base_sha = _fetch_pinned_refs(pr=pr, repo_root=repo_root, git_bin=git_bin, run_fn=run_fn)

    tmp_dir = Path(tempfile.mkdtemp(prefix=f"fc-pr-review-{pr.number}-"))
    worktree_path = tmp_dir / "checkout"
    worktree_created = False
    try:
        run_git(
            ["worktree", "add", "--detach", str(worktree_path), pr.head_ref_oid],
            cwd=repo_root,
            git_bin=git_bin,
            run_fn=run_fn,
        )
        worktree_created = True

        checked_out_head = run_git(
            ["rev-parse", "HEAD"],
            cwd=worktree_path,
            git_bin=git_bin,
            run_fn=run_fn,
        ).stdout.strip()
        if checked_out_head != pr.head_ref_oid:
            raise StaleHeadError(
                f"Detached worktree HEAD mismatch: expected `{pr.head_ref_oid}`, "
                f"got `{checked_out_head}`."
            )

        diff_range = f"{base_sha}...{pr.head_ref_oid}"
        diff_text = run_git(
            ["diff", "--no-ext-diff", diff_range],
            cwd=worktree_path,
            git_bin=git_bin,
            run_fn=run_fn,
        ).stdout
        names_stdout = run_git(
            ["-c", "core.quotepath=false", "diff", "--name-only", diff_range],
            cwd=worktree_path,
            git_bin=git_bin,
            run_fn=run_fn,
        ).stdout
        changed_files = [
            normalize_repo_path(line) for line in names_stdout.splitlines() if line.strip()
        ]

        status_before = run_git(
            ["status", "--porcelain"],
            cwd=worktree_path,
            git_bin=git_bin,
            run_fn=run_fn,
        ).stdout

        seat_results = execute_council_seats(
            pr=pr,
            worktree_path=worktree_path,
            base_sha=base_sha,
            diff_text=diff_text,
            changed_files=changed_files,
            charters=selected_charters,
            available_runners=available_runners,
            review_timeout_sec=trusted_config.review_timeout_sec,
            runner_factory=runner_factory,
        )

        status_after = run_git(
            ["status", "--porcelain"],
            cwd=worktree_path,
            git_bin=git_bin,
            run_fn=run_fn,
        ).stdout
        read_only_violation = status_after != status_before
        read_only_detail = (
            f"Worktree mutated during review: {status_after.strip() or '(status changed)'}"
            if read_only_violation
            else ""
        )
    finally:
        if worktree_created or worktree_path.exists():
            run_git(
                ["worktree", "remove", "--force", str(worktree_path)],
                cwd=repo_root,
                git_bin=git_bin,
                run_fn=run_fn,
                check=False,
            )
        shutil.rmtree(tmp_dir, ignore_errors=True)

    succeeded_review_results = [
        seat.review_result
        for seat in seat_results
        if seat.status == "ok" and seat.review_result is not None
    ]
    merged = merge_and_dedupe_shard_findings(
        succeeded_review_results,
        run_id=f"pr-{pr.number}",
        round_num=0,
    )
    final_findings = enforce_evidence_requirement(merged.findings)

    pr_body_validation = validate_pr_body(pr.body)
    hygiene = run_hygiene_checks(changed_files)

    latest_head_sha, fresh_checks = fetch_fresh_head_and_checks(
        pr.number,
        repo_root=repo_root,
        gh_bin=gh_bin,
        run_fn=run_fn,
    )
    if latest_head_sha != pr.head_ref_oid:
        raise StaleHeadError(
            f"PR #{pr.number} received new commits during review "
            f"(reviewed `{pr.head_ref_oid}`, latest `{latest_head_sha}`). "
            "Refusing to publish stale review evidence; re-run against the latest commit."
        )

    ci_summary = evaluate_status_checks(fresh_checks)
    verdict, verdict_reasons = compute_verdict(
        findings=final_findings,
        seat_results=seat_results,
        expected_seats=seats,
        ci_summary=ci_summary,
        pr_body_validation=pr_body_validation,
        hygiene=hygiene,
        read_only_violation=read_only_violation,
    )

    report = render_report(
        CouncilReportData(
            pr=pr,
            reviewed_base_sha=base_sha,
            reviewed_head_sha=pr.head_ref_oid,
            changed_files=changed_files,
            expected_seats=seats,
            seat_results=seat_results,
            findings=final_findings,
            ci_summary=ci_summary,
            pr_body_validation=pr_body_validation,
            hygiene=hygiene,
            read_only_violation=read_only_violation,
            read_only_detail=read_only_detail,
            verdict=verdict,
            verdict_reasons=verdict_reasons,
        )
    )

    if not dry_run:
        upsert_pr_comment(
            pr_number=pr.number,
            head_sha=pr.head_ref_oid,
            body=report,
            repo_root=repo_root,
            gh_bin=gh_bin,
            run_fn=run_fn,
        )

    return EXIT_OK, report


def _parse_positive_pr(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Expected positive integer for --pr, got {raw!r}"
        ) from exc
    if value < 1:
        raise argparse.ArgumentTypeError(f"--pr must be a positive integer (>= 1), got {value}")
    return value


def _parse_seats(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Expected integer between {MIN_SEATS} and {MAX_SEATS} for --seats, got {raw!r}"
        ) from exc
    if not (MIN_SEATS <= value <= MAX_SEATS):
        raise argparse.ArgumentTypeError(
            f"--seats must be between {MIN_SEATS} and {MAX_SEATS}, got {value}"
        )
    return value


def build_arg_parser() -> argparse.ArgumentParser:
    """Build minimalist CLI parser (`--pr`, `--seats`, `--dry-run`)."""
    parser = argparse.ArgumentParser(
        description=(
            "Run a local multi-seat read-only Council PR review for ForgeCruise protected_branches."
        )
    )
    parser.add_argument(
        "--pr",
        required=True,
        type=_parse_positive_pr,
        help="Target GitHub Pull Request number (positive integer).",
    )
    parser.add_argument(
        "--seats",
        type=_parse_seats,
        default=DEFAULT_SEATS,
        help=(
            f"Number of blind reviewer seats ({MIN_SEATS}..{MAX_SEATS}, default: {DEFAULT_SEATS})."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the rendered Advisory Markdown report locally without posting a PR comment.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        exit_code, report = run_protected_branch_review(
            pr_number=args.pr,
            seats=args.seats,
            dry_run=args.dry_run,
        )
    except ReviewToolError as exc:
        sys.stderr.write(f"Error: {redact_text(str(exc))}\n")
        return exc.exit_code
    sys.stdout.write(report)
    if not report.endswith("\n"):
        sys.stdout.write("\n")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
