#!/usr/bin/env python3
"""Lightweight local multi-seat Council PR reviewer for protected branches & Promotion PRs.

Reuses the shared `forgecruise.council` core (`SEAT_CATALOG`, `CouncilExecutionPlan`,
`resolve_pr_council_trigger`, `build_pr_seat_spec`, `execute_council_seats`) alongside
`CodexRunner`, `AntigravityRunner`, `enforce_evidence_requirement`, `validate_pr_body`,
and `redact_text` to produce auditable Advisory merge-readiness evidence on a SHA-pinned
detached checkout without executing untrusted PR code locally.
"""

from __future__ import annotations

import argparse
import inspect
import json
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from forgecruise.config import (  # noqa: E402
    ConfigError,
    CouncilMemberConfig,
    ProjectConfig,
    RunnerKind,
    WorkspaceContext,
    detect_git_origin_url,
    find_single_repo_root,
    find_workspace_root,
    normalize_git_url,
    resolve_workspace,
)
from forgecruise.council import (  # noqa: E402
    DEFAULT_COUNCIL_SEATS,
    MAX_COUNCIL_SEATS,
    MIN_COUNCIL_SEATS,
    SEAT_CATALOG,
    BoundCouncilTarget,
    CouncilExecutionPlan,
    CouncilSeatResult,
    CouncilTriggerReason,
    CouncilVerdict,
    PrCouncilTriggerResult,
    PromotionMatchResult,
    PromotionMatchSource,
    ResolvedCouncilMember,
    SeatCharter,
    UnavailableSeatPolicy,
    build_pr_seat_spec,
    format_member_model_effort,
    format_seat_note_cell,
    format_seat_runner_cell,
    resolve_pr_council_trigger,
    seat_effective_model_effort,
    seat_effective_runner_name,
)
from forgecruise.council import (  # noqa: E402
    execute_council_seats as execute_shared_council_seats,
)
from forgecruise.detect import probe_runner_capabilities  # noqa: E402
from forgecruise.hosts._common import (  # noqa: E402
    DEFAULT_GIT_TIMEOUT_SEC,
    build_host_subprocess_env,
    validate_commit_sha,
)
from forgecruise.hosts.github import DEFAULT_GH_TIMEOUT_SEC, FAILED_CHECK_CONCLUSIONS  # noqa: E402
from forgecruise.models import (  # noqa: E402
    DiffManifestEntry,
    FindingDisposition,
    FindingSeverity,
    ReasoningEffort,
    ReviewFinding,
    ReviewRequest,
    ReviewResult,
    SpecContract,
    validate_git_branch_name,
)
from forgecruise.pr_report import PrBodyValidationResult, validate_pr_body  # noqa: E402
from forgecruise.projections import redact_text  # noqa: E402
from forgecruise.review import (  # noqa: E402
    ReadOnlyReviewViolationError,
    assert_readonly_worktree_unchanged,
    enforce_evidence_requirement,
    includes_lesson_store,
    merge_and_dedupe_shard_findings,
)
from forgecruise.runners.antigravity import AntigravityRunner  # noqa: E402
from forgecruise.runners.codex import CodexRunner  # noqa: E402
from forgecruise.specs import FilesystemSpecStore  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE_OR_GATE = 2
EXIT_STALE_HEAD = 3

MIN_SEATS = MIN_COUNCIL_SEATS
MAX_SEATS = MAX_COUNCIL_SEATS
DEFAULT_SEATS = DEFAULT_COUNCIL_SEATS

# Backward-compatible type alias for callers importing `SeatRunResult`.
SeatRunResult = CouncilSeatResult

COMMENT_MARKER_PREFIX = "<!-- forgecruise-protected-review:sha="
COMMENT_MARKER_SUFFIX = " -->"

PR_VIEW_FIELDS = (
    "number,title,body,baseRefName,headRefName,baseRefOid,headRefOid,"
    "isCrossRepository,url,state,statusCheckRollup"
)
PR_FRESH_CHECK_FIELDS = (
    "baseRefName,baseRefOid,headRefName,headRefOid,isCrossRepository,statusCheckRollup"
)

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


class ReviewToolError(RuntimeError):
    """Operational error raised on Git, GitHub, or runner preflight failures."""

    def __init__(self, message: str, *, exit_code: int = EXIT_ERROR) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class StaleHeadError(ReviewToolError):
    """Raised when the PR head SHA or branch identity changes before publication."""

    def __init__(self, message: str) -> None:
        super().__init__(message, exit_code=EXIT_STALE_HEAD)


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
    is_cross_repository: bool = False


@dataclass(frozen=True)
class FreshPrState:
    """Fresh pre-publish PR metadata re-queried immediately before verdict/publish."""

    head_ref_oid: str
    base_ref_oid: str
    status_check_rollup: list[dict[str, Any]] = field(default_factory=list)
    base_ref_name: str | None = None
    head_ref_name: str | None = None
    is_cross_repository: bool | None = None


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
class CouncilReportData:
    """All deterministic evidence and Council findings used to render the PR report."""

    pr: PullRequestMetadata
    reviewed_base_sha: str
    reviewed_head_sha: str
    changed_files: list[str]
    expected_seats: int
    seat_results: Sequence[CouncilSeatResult]
    findings: list[ReviewFinding]
    ci_summary: CheckRollupSummary
    pr_body_validation: PrBodyValidationResult
    hygiene: HygieneCheckResult
    read_only_violation: bool
    read_only_detail: str
    verdict: CouncilVerdict
    verdict_reasons: list[str]
    trigger: CouncilTriggerReason = CouncilTriggerReason.PROTECTED_BRANCH
    promotion_match: PromotionMatchResult | None = None
    target_tip_sha: str | None = None


@dataclass(frozen=True)
class LocalMemberSlot:
    """Bound local Council member slot keeping exact index alignment even when binary is absent."""

    member_index: int
    member: ResolvedCouncilMember
    bin_path: str | None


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
RunnerFactoryFn = Callable[..., ReviewRunnerProtocol]


def comment_marker_for_sha(head_sha: str) -> str:
    """Return the hidden HTML comment marker keyed by the reviewed commit SHA."""
    return f"{COMMENT_MARKER_PREFIX}{head_sha}{COMMENT_MARKER_SUFFIX}"


def normalize_repo_path(path: str) -> str:
    """Normalize a repository-relative path without stripping leading dots on dotfiles."""
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _workspace_matches_repo(ctx: WorkspaceContext, repo_root: Path) -> bool:
    """Verify a resolved control-plane `WorkspaceContext` belongs to `repo_root`."""
    try:
        if ctx.target_repo.resolve() == repo_root.resolve():
            return True
    except OSError:
        pass
    if ctx.config.repo_url:
        origin_url = detect_git_origin_url(repo_root)
        if origin_url and normalize_git_url(origin_url) == normalize_git_url(ctx.config.repo_url):
            return True
    return False


def load_trusted_workspace(
    repo_root: Path,
    *,
    workspace_path: Path | None = None,
    project: str | None = None,
) -> tuple[ProjectConfig, FilesystemSpecStore | None]:
    """Load trusted host/control-plane `(ProjectConfig, FilesystemSpecStore | None)`.

    NEVER inspects or loads configuration or Specs from an untrusted PR checkout.
    Falls back to defaults ONLY when no config exists; reports corrupt explicit config honestly.
    """
    explicit = workspace_path is not None or (project is not None and bool(project.strip()))
    start_path = workspace_path.expanduser().resolve() if workspace_path is not None else repo_root
    try:
        if explicit:
            ctx = resolve_workspace(
                start_path,
                project=project,
                explicit_path=(workspace_path is not None),
            )
        else:
            ctx = resolve_workspace(repo_root)
    except ConfigError as exc:
        if explicit:
            raise ReviewToolError(
                f"Failed to load explicit ForgeCruise workspace/config: {exc}",
                exit_code=EXIT_USAGE_OR_GATE,
            ) from exc
        resolved_root = repo_root.resolve()
        has_local_cfg = (
            find_single_repo_root(resolved_root) == resolved_root
            or find_workspace_root(resolved_root) == resolved_root
        )
        if has_local_cfg and "no project was selected" not in str(exc).lower():
            raise ReviewToolError(
                f"Corrupt ForgeCruise configuration at {resolved_root}: {exc}",
                exit_code=EXIT_USAGE_OR_GATE,
            ) from exc
        return ProjectConfig(), None

    verified_repo = _workspace_matches_repo(ctx, repo_root)
    if explicit and not verified_repo:
        raise ReviewToolError(
            f"Resolved workspace project ({ctx.project_id or ctx.control_root}) targets "
            f"{ctx.target_repo}, which does not match repository {repo_root}.",
            exit_code=EXIT_USAGE_OR_GATE,
        )
    spec_store: FilesystemSpecStore | None = None
    if verified_repo and ctx.specs_root.is_dir():
        spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    return ctx.config, spec_store


def load_trusted_project_config(repo_root: Path) -> ProjectConfig:
    """Backward-compatible wrapper returning trusted host/control-plane `ProjectConfig`."""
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
    try:
        validate_git_branch_name(base_ref_name, field_name="baseRefName")
    except ValueError as exc:
        raise ReviewToolError(str(exc)) from exc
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
        is_cross_repository=bool(payload.get("isCrossRepository", False)),
    )


def fetch_fresh_pr_state(
    pr_number: int,
    *,
    repo_root: Path,
    gh_bin: str = "gh",
    run_fn: SubprocessRunFn = _default_subprocess_run,
) -> FreshPrState:
    """Re-query fresh PR refs, cross-repo status, head SHA, and checks before verdict/publish."""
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
    base_ref_name = (
        str(payload["baseRefName"]).strip()
        if "baseRefName" in payload and payload["baseRefName"] is not None
        else None
    )
    head_ref_name = (
        str(payload["headRefName"]).strip()
        if "headRefName" in payload and payload["headRefName"] is not None
        else None
    )
    is_cross_repo = (
        bool(payload["isCrossRepository"])
        if "isCrossRepository" in payload and payload["isCrossRepository"] is not None
        else None
    )
    return FreshPrState(
        base_ref_oid=_validate_sha_or_error(payload.get("baseRefOid"), field_name="baseRefOid"),
        head_ref_oid=head_ref_oid,
        status_check_rollup=checks,
        base_ref_name=base_ref_name,
        head_ref_name=head_ref_name,
        is_cross_repository=is_cross_repo,
    )


def fetch_fresh_head_and_checks(
    pr_number: int,
    *,
    repo_root: Path,
    gh_bin: str = "gh",
    run_fn: SubprocessRunFn = _default_subprocess_run,
) -> tuple[str, list[dict[str, Any]]]:
    """Backward-compatible helper returning `(headRefOid, statusCheckRollup)`."""
    fresh = fetch_fresh_pr_state(pr_number, repo_root=repo_root, gh_bin=gh_bin, run_fn=run_fn)
    return fresh.head_ref_oid, fresh.status_check_rollup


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


def _binary_name_for_runner(runner_name: str) -> str:
    if runner_name == RunnerKind.CODEX.value:
        return "codex"
    if runner_name == RunnerKind.ANTIGRAVITY.value:
        return "agy"
    raise ReviewToolError(f"Unsupported runner {runner_name!r}", exit_code=EXIT_USAGE_OR_GATE)


def default_runner_factory(
    runner_name: str,
    bin_path: str,
    timeout_sec: int,
    *,
    model: str | None = None,
    effort: ReasoningEffort | None = None,
) -> ReviewRunnerProtocol:
    """Instantiate an existing read-only `CodexRunner` or `AntigravityRunner`."""
    if runner_name == "codex":
        return CodexRunner(
            codex_bin=bin_path,
            model=model,
            effort=effort,
            review_timeout_sec=timeout_sec,
        )
    if runner_name == "antigravity":
        return AntigravityRunner(
            agy_bin=bin_path,
            model=model,
            effort=effort,
            review_timeout_sec=timeout_sec,
        )
    raise ReviewToolError(f"Unsupported runner {runner_name!r}", exit_code=EXIT_USAGE_OR_GATE)


def _invoke_runner_factory(
    runner_factory: RunnerFactoryFn,
    runner_name: str,
    bin_path: str,
    timeout_sec: int,
    *,
    model: str | None,
    effort: ReasoningEffort | None,
) -> ReviewRunnerProtocol:
    """Call `runner_factory` preserving legacy 3-argument `(runner_name, bin_path, timeout_sec)`."""
    accepts_model_effort = False
    try:
        sig = inspect.signature(runner_factory)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        accepts_model_effort = has_var_kw or (
            "model" in sig.parameters and "effort" in sig.parameters
        )
    except (TypeError, ValueError):
        accepts_model_effort = False
    if accepts_model_effort:
        return runner_factory(
            runner_name,
            bin_path,
            timeout_sec,
            model=model,
            effort=effort,
        )
    return runner_factory(runner_name, bin_path, timeout_sec)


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


def build_seat_spec(
    pr: PullRequestMetadata,
    charter: SeatCharter,
    *,
    trigger: CouncilTriggerReason = CouncilTriggerReason.PROTECTED_BRANCH,
    matched_spec_id: str | None = None,
    promotion_source: PromotionMatchSource | None = None,
    member_model: str | None = None,
    member_effort: ReasoningEffort | None = None,
) -> SpecContract:
    """Build an in-memory `SpecContract` encoding one blind seat's charter (zero lessons)."""
    return build_pr_seat_spec(
        pr,
        charter,
        trigger=trigger,
        matched_spec_id=matched_spec_id,
        promotion_source=promotion_source,
        member_model=member_model,
        member_effort=member_effort,
    )


def _resolve_local_member_slots(
    *,
    effective_seats: int,
    cli_members: Sequence[CouncilMemberConfig | dict[str, Any]] | None,
    trusted_config: ProjectConfig,
    which_fn: Callable[[str], str | None],
) -> list[LocalMemberSlot]:
    """Resolve ordered bound `LocalMemberSlot` records honoring CLI/config & failover policy."""
    explicit_source: Literal["cli", "configured"] | None = None
    explicit_configs: list[CouncilMemberConfig] = []

    if cli_members:
        explicit_source = "cli"
        for idx, raw in enumerate(cli_members):
            if isinstance(raw, CouncilMemberConfig):
                explicit_configs.append(raw)
            else:
                try:
                    explicit_configs.append(CouncilMemberConfig.model_validate(raw))
                except (ValidationError, ConfigError) as exc:
                    raise ReviewToolError(
                        f"Invalid --member #{idx + 1}: {exc}",
                        exit_code=EXIT_USAGE_OR_GATE,
                    ) from exc
    elif trusted_config.review_policy.council.members:
        explicit_source = "configured"
        explicit_configs = list(trusted_config.review_policy.council.members)

    policy = trusted_config.review_policy.council
    if explicit_configs:
        assert explicit_source is not None
        if len(explicit_configs) > effective_seats:
            raise ReviewToolError(
                f"Configured Council member pool has {len(explicit_configs)} entries, "
                f"exceeding seats={effective_seats}.",
                exit_code=EXIT_USAGE_OR_GATE,
            )
        slots: list[LocalMemberSlot] = []
        missing_bins: list[tuple[str, str]] = []
        for idx, entry in enumerate(explicit_configs):
            bin_name = _binary_name_for_runner(entry.runner.value)
            resolved_bin = which_fn(bin_name)
            if not resolved_bin:
                missing_bins.append((entry.runner.value, bin_name))
            slots.append(
                LocalMemberSlot(
                    member_index=idx,
                    member=ResolvedCouncilMember(
                        runner_kind=entry.runner.value,
                        model=entry.model,
                        effort=entry.effort,
                        source=explicit_source,
                    ),
                    bin_path=resolved_bin,
                )
            )

        if missing_bins:
            if policy.unavailable_seat_policy == "fail_closed":
                first_runner, first_bin = missing_bins[0]
                raise ReviewToolError(
                    f"Required Council member CLI `{first_bin}` (runner `{first_runner}`) "
                    "not found on PATH.",
                    exit_code=EXIT_USAGE_OR_GATE,
                )
            has_present_slot = any(slot.bin_path is not None for slot in slots)
            if not has_present_slot:
                configured_kinds = {slot.member.runner_kind for slot in slots}
                has_external_peer = False
                if policy.auto_detect_peer_runner:
                    for peer_kind in (RunnerKind.CODEX.value, RunnerKind.ANTIGRAVITY.value):
                        if peer_kind not in configured_kinds and which_fn(
                            _binary_name_for_runner(peer_kind)
                        ):
                            has_external_peer = True
                            break
                if not has_external_peer:
                    first_runner, first_bin = missing_bins[0]
                    raise ReviewToolError(
                        f"No healthy headless reviewer CLI found on PATH to satisfy Council "
                        f"member `{first_runner}` (`{first_bin}`).",
                        exit_code=EXIT_USAGE_OR_GATE,
                    )
        return slots

    available = detect_available_runners(which_fn=which_fn)
    if not available:
        raise ReviewToolError(
            "No supported reviewer CLI found on PATH (install `codex` and/or `agy`).",
            exit_code=EXIT_USAGE_OR_GATE,
        )
    return [
        LocalMemberSlot(
            member_index=idx,
            member=ResolvedCouncilMember(
                runner_kind=runner_name,
                model=None,
                effort=None,
                source="primary" if idx == 0 else "auto_peer",
            ),
            bin_path=bin_path,
        )
        for idx, (runner_name, bin_path) in enumerate(available)
    ]


def _resolve_local_member_pool(
    *,
    effective_seats: int,
    cli_members: Sequence[CouncilMemberConfig | dict[str, Any]] | None,
    trusted_config: ProjectConfig,
    which_fn: Callable[[str], str | None],
) -> tuple[list[ResolvedCouncilMember], list[str | None]]:
    """Backward-compatible wrapper returning `(members, optional_bin_paths)`."""
    slots = _resolve_local_member_slots(
        effective_seats=effective_seats,
        cli_members=cli_members,
        trusted_config=trusted_config,
        which_fn=which_fn,
    )
    return [slot.member for slot in slots], [slot.bin_path for slot in slots]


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
    diff_manifest: Sequence[DiffManifestEntry] = (),
    runner_factory: RunnerFactoryFn = default_runner_factory,
    trigger: CouncilTriggerReason = CouncilTriggerReason.PROTECTED_BRANCH,
    promotion_match: PromotionMatchResult | None = None,
    resolved_members: Sequence[ResolvedCouncilMember] | None = None,
    member_slots: Sequence[LocalMemberSlot] | None = None,
    max_parallel_seats: int | None = None,
    unavailable_seat_policy: UnavailableSeatPolicy = "peer_runner",
    auto_detect_peer_runner: bool = True,
    which_fn: Callable[[str], str | None] = shutil.which,
    worktree_integrity_check: Callable[[], str | None] | None = None,
    model_retry_delays: Sequence[float] | None = None,
    transient_retry_delays: Sequence[float] | None = None,
) -> list[CouncilSeatResult]:
    """Run all selected Council seats concurrently via the shared `forgecruise.council` core."""
    seats = len(charters)
    if member_slots is not None:
        slots = list(member_slots)
    elif resolved_members is not None:
        slots = [
            LocalMemberSlot(
                member_index=idx,
                member=member,
                bin_path=(available_runners[idx][1] if idx < len(available_runners) else None),
            )
            for idx, member in enumerate(resolved_members)
        ]
    else:
        slots = [
            LocalMemberSlot(
                member_index=idx,
                member=ResolvedCouncilMember(
                    runner_kind=runner_name,
                    model=None,
                    effort=None,
                    source="primary" if idx == 0 else "auto_peer",
                ),
                bin_path=bin_path,
            )
            for idx, (runner_name, bin_path) in enumerate(available_runners)
        ]

    members = tuple(slot.member for slot in slots)
    member_targets: list[BoundCouncilTarget] = []
    for slot in slots:
        runner_inst = (
            _invoke_runner_factory(
                runner_factory,
                slot.member.runner_kind,
                slot.bin_path,
                review_timeout_sec,
                model=slot.member.model,
                effort=slot.member.effort,
            )
            if slot.bin_path is not None
            else None
        )
        member_targets.append(
            BoundCouncilTarget(
                source=slot.member.source,
                member_index=slot.member_index,
                member=slot.member,
                runner=runner_inst,
                executable=slot.bin_path,
            )
        )

    def _local_auto_peer_factory(peer_kind: str) -> BoundCouncilTarget | None:
        bin_name = _binary_name_for_runner(peer_kind)
        peer_bin = which_fn(bin_name)
        if not peer_bin:
            return None
        if runner_factory is default_runner_factory and which_fn is shutil.which:
            caps = probe_runner_capabilities(peer_kind, binary=peer_bin)
            if not caps.supports_readonly_review or not caps.review_flags:
                return None
            peer_bin = caps.binary or peer_bin
        peer_runner = _invoke_runner_factory(
            runner_factory,
            peer_kind,
            peer_bin,
            review_timeout_sec,
            model=None,
            effort=None,
        )
        return BoundCouncilTarget(
            source="auto_peer",
            member_index=None,
            member=ResolvedCouncilMember(
                runner_kind=peer_kind,
                model=None,
                effort=None,
                source="auto_peer",
            ),
            runner=peer_runner,
            executable=peer_bin,
        )

    def _seat_target_factory(seat_idx: int, base_target: BoundCouncilTarget) -> BoundCouncilTarget:
        if seat_idx < len(member_targets) or base_target.executable is None:
            return base_target
        fresh_runner = _invoke_runner_factory(
            runner_factory,
            base_target.member.runner_kind,
            base_target.executable,
            review_timeout_sec,
            model=base_target.member.model,
            effort=base_target.member.effort,
        )
        return BoundCouncilTarget(
            source=base_target.source,
            member_index=base_target.member_index,
            member=base_target.member,
            runner=fresh_runner,
            executable=base_target.executable,
        )

    plan = CouncilExecutionPlan(
        trigger=trigger,
        effective_mode="advisory",
        seats=seats,
        max_parallel_seats=max(1, min(seats, max_parallel_seats or seats)),
        members=members,
        unavailable_seat_policy=unavailable_seat_policy,
        auto_detect_peer_runner=auto_detect_peer_runner,
    )
    execution = execute_shared_council_seats(
        plan=plan,
        run_id=f"pr-{pr.number}",
        round_num=0,
        worktree_path=worktree_path,
        base_sha=base_sha,
        head_sha=pr.head_ref_oid,
        diff_text=diff_text,
        changed_files=changed_files,
        diff_manifest=diff_manifest,
        target_branch=pr.base_ref_name,
        include_working_tree=False,
        timeout_sec=review_timeout_sec,
        build_seat_spec_fn=lambda charter, member: build_pr_seat_spec(
            pr,
            charter,
            trigger=trigger,
            matched_spec_id=promotion_match.matched_spec_id if promotion_match else None,
            promotion_source=promotion_match.source if promotion_match else None,
            member_model=member.model,
            member_effort=member.effort,
        ),
        member_targets=member_targets,
        auto_peer_factory=_local_auto_peer_factory,
        seat_target_factory=_seat_target_factory,
        seat_run_id_fn=lambda seat_idx, charter: (
            f"pr-{pr.number}-seat-{seat_idx}-{charter.seat_id}"
        ),
        which_fn=which_fn,
        worktree_integrity_check=worktree_integrity_check,
        model_retry_delays=model_retry_delays,
        transient_retry_delays=transient_retry_delays,
        allow_unlabeled_test_double_peer=(runner_factory is not default_runner_factory),
    )
    return list(execution.seat_results)


def compute_verdict(
    *,
    findings: Sequence[ReviewFinding],
    seat_results: Sequence[CouncilSeatResult],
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
            "Read-only integrity violation: worktree status or HEAD changed during seat execution."
        )
    if hygiene.violations:
        blocking_reasons.append(
            f"Repository hygiene violation(s) detected ({len(hygiene.violations)})."
        )

    if blocking_reasons:
        return CouncilVerdict.DO_NOT_MERGE_RECOMMENDED, blocking_reasons

    incomplete_reasons: list[str] = []
    failed_seats = [
        seat for seat in seat_results if seat.status != "ok" or seat.review_result is None
    ]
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
    succeeded_seats = sum(
        1 for seat in data.seat_results if seat.status == "ok" and seat.review_result is not None
    )

    is_protected = data.trigger in (
        CouncilTriggerReason.PROTECTED_BRANCH,
        CouncilTriggerReason.PROTECTED_PROMOTION,
    )
    target_suffix = " (protected)" if is_protected else " (promotion target)"
    lines: list[str] = [
        marker,
        "## Protected Branch & Promotion Council Review (Advisory)",
        "",
        f"**Verdict:** `{data.verdict.value}`",
        "",
        f"- **PR:** #{data.pr.number} — {data.pr.title or '(untitled)'}",
        f"- **Trigger:** `{data.trigger.value}`",
        f"- **Target Branch:** `{data.pr.base_ref_name}`{target_suffix}",
        f"- **Head Branch:** `{data.pr.head_ref_name}`",
    ]
    if data.promotion_match is not None and data.promotion_match.is_promotion:
        prov_str = (
            data.promotion_match.source.value
            if data.promotion_match.source is not None
            else "unknown"
        )
        if data.promotion_match.matched_spec_id:
            lines.append(
                f"- **Promotion Provenance:** `{prov_str}` "
                f"(Spec `{data.promotion_match.matched_spec_id}`)"
            )
        else:
            lines.append(f"- **Promotion Provenance:** `{prov_str}`")
    reassigned_n = sum(1 for seat in data.seat_results if seat.reassigned_from is not None)
    assigned_kinds = {seat.runner_name for seat in data.seat_results}
    succeeded_kinds = {
        eff_name
        for seat in data.seat_results
        if seat.status == "ok"
        and seat.review_result is not None
        and (eff_name := seat_effective_runner_name(seat)) is not None
    }
    degraded_homogeneity = len(assigned_kinds) > 1 and len(succeeded_kinds) < len(assigned_kinds)

    base_label = (
        f"base `{data.reviewed_base_sha}`, target tip `{data.target_tip_sha}`"
        if data.target_tip_sha and data.target_tip_sha != data.reviewed_base_sha
        else f"base `{data.reviewed_base_sha}`"
    )
    lines.extend(
        [
            f"- **Reviewed Commit:** `{data.reviewed_head_sha}` ({base_label})",
            f"- **Changed Files:** {len(data.changed_files)}",
            f"- **Council Seats:** {succeeded_seats}/{data.expected_seats} succeeded",
        ]
    )
    if reassigned_n > 0:
        homogeneity_note = (
            " (degraded homogeneity — single-identity fallback, not independent multi-seat quorum)"
            if degraded_homogeneity
            else " (homogeneity unchanged)"
        )
        lines.append(f"- **Peer Reassignments:** {reassigned_n} seat(s){homogeneity_note}")
    lines.extend(
        [
            "- **Mode:** Advisory (local multi-seat read-only review; "
            "zero local PR code execution)",
            "",
            "### Verdict Rationale",
        ]
    )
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
        else "Worktree status and HEAD unchanged before and after seat execution."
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
            "| Seat | Charter | Runner | Model / Effort | Status | Findings | Duration | Notes |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )

    for seat in data.seat_results:
        findings_count = len(seat.review_result.findings) if seat.review_result else 0
        duration_str = f"{seat.duration_ms / 1000:.1f}s"
        eff_model, eff_effort = seat_effective_model_effort(seat)
        model_effort = format_member_model_effort(eff_model, eff_effort)
        runner_cell = format_seat_runner_cell(seat)
        note_cell = format_seat_note_cell(seat)
        lines.append(
            f"| {seat.seat_index} | `{seat.charter.seat_id}` | {runner_cell} | "
            f"`{_escape_md_cell(model_effort)}` | `{seat.status}` | {findings_count} | "
            f"{duration_str} | {note_cell} |"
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
                ["fetch", "--no-tags", "--", "origin", f"refs/heads/{pr.base_ref_name}"],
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
        ["fetch", "--no-tags", "--", "origin", f"refs/heads/{pr.base_ref_name}"],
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
    seats: int | None = None,
    seats_explicit: bool | None = None,
    dry_run: bool = False,
    promotion: bool = False,
    members: Sequence[CouncilMemberConfig | dict[str, Any]] | None = None,
    workspace_path: Path | None = None,
    project: str | None = None,
    cwd: Path | None = None,
    project_config: ProjectConfig | None = None,
    spec_store: FilesystemSpecStore | None = None,
    run_fn: SubprocessRunFn = _default_subprocess_run,
    which_fn: Callable[[str], str | None] = shutil.which,
    runner_factory: RunnerFactoryFn = default_runner_factory,
) -> tuple[int, str]:
    """Execute the full local multi-seat Council review flow and return `(exit_code, output)`."""
    if seats is not None and not (MIN_SEATS <= seats <= MAX_SEATS):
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
    if project_config is not None:
        trusted_config = project_config
        trusted_spec_store = spec_store
    else:
        trusted_config, loaded_store = load_trusted_workspace(
            repo_root, workspace_path=workspace_path, project=project
        )
        trusted_spec_store = spec_store if spec_store is not None else loaded_store

    use_explicit_seats = seats is not None and seats_explicit is not False
    effective_seats = (
        seats
        if use_explicit_seats and seats is not None
        else trusted_config.review_policy.council.seats
    )
    if not (MIN_SEATS <= effective_seats <= MAX_SEATS):
        raise ReviewToolError(
            f"Council seats must be between {MIN_SEATS} and {MAX_SEATS}, got {effective_seats}",
            exit_code=EXIT_USAGE_OR_GATE,
        )

    pr = fetch_pr_metadata(pr_number, repo_root=repo_root, gh_bin=gh_bin, run_fn=run_fn)
    trigger_result: PrCouncilTriggerResult = resolve_pr_council_trigger(
        trusted_config,
        title=pr.title,
        body=pr.body,
        head_ref_name=pr.head_ref_name,
        base_ref_name=pr.base_ref_name,
        is_cross_repository=pr.is_cross_repository,
        spec_store=trusted_spec_store,
        explicit_promotion=promotion,
    )
    if trigger_result.trigger is None:
        if trigger_result.error:
            raise ReviewToolError(trigger_result.error, exit_code=EXIT_USAGE_OR_GATE)
        patterns = ", ".join(trusted_config.protected_branches)
        raise ReviewToolError(
            f"PR #{pr.number} targets `{pr.base_ref_name}`, which is neither in protected_branches "
            f"({patterns}) nor a recognized Promotion PR. Refusing to run Council review "
            "(pass `--promotion` to review an explicit Promotion PR).",
            exit_code=EXIT_USAGE_OR_GATE,
        )

    member_slots = _resolve_local_member_slots(
        effective_seats=effective_seats,
        cli_members=members,
        trusted_config=trusted_config,
        which_fn=which_fn,
    )
    resolved_members = [slot.member for slot in member_slots]
    available_runners = [(slot.member.runner_kind, slot.bin_path or "") for slot in member_slots]
    council_cfg = trusted_config.review_policy.council
    effective_max_parallel = max(1, min(effective_seats, council_cfg.max_parallel_seats))

    selected_charters = SEAT_CATALOG[:effective_seats]
    base_sha = _fetch_pinned_refs(pr=pr, repo_root=repo_root, git_bin=git_bin, run_fn=run_fn)

    tmp_dir = Path(tempfile.mkdtemp(prefix=f"fc-pr-review-{pr.number}-"))
    worktree_path = tmp_dir / "checkout"
    worktree_created = False
    status_before: str | None = None
    integrity_checked_post = False
    seat_results: list[CouncilSeatResult] = []
    read_only_violation = False
    read_only_detail = ""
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

        merge_base_proc = run_git(
            ["merge-base", base_sha, pr.head_ref_oid],
            cwd=worktree_path,
            git_bin=git_bin,
            run_fn=run_fn,
            check=False,
        )
        merge_base_cand = merge_base_proc.stdout.strip()
        if (
            merge_base_proc.returncode != 0
            or len(merge_base_cand) != 40
            or not all(ch in "0123456789abcdefABCDEF" for ch in merge_base_cand)
        ):
            raise ReviewToolError(
                f"Failed to resolve merge-base between target `{base_sha}` and PR head "
                f"`{pr.head_ref_oid}` (exit={merge_base_proc.returncode})."
            )
        effective_base_sha = merge_base_cand

        diff_range = f"{effective_base_sha}...{pr.head_ref_oid}"
        diff_text = run_git(
            ["diff", "--no-ext-diff", diff_range],
            cwd=worktree_path,
            git_bin=git_bin,
            run_fn=run_fn,
        ).stdout
        diff_manifest: list[DiffManifestEntry] = []
        status_proc = run_git(
            ["diff", "--no-color", "--name-status", "--no-renames", "-z", diff_range, "--"],
            cwd=worktree_path,
            git_bin=git_bin,
            run_fn=run_fn,
            check=False,
        )
        numstat_proc = run_git(
            ["diff", "--no-color", "--numstat", "--no-renames", "-z", diff_range, "--"],
            cwd=worktree_path,
            git_bin=git_bin,
            run_fn=run_fn,
            check=False,
        )
        if status_proc.returncode == 0 and status_proc.stdout:
            tokens = status_proc.stdout.split("\x00")
            if tokens and tokens[-1] == "":
                tokens.pop()
            numstat_map: dict[str, tuple[bool, int | None, int | None]] = {}
            if numstat_proc.returncode == 0 and numstat_proc.stdout:
                for rec in (r for r in numstat_proc.stdout.split("\x00") if r):
                    parts = rec.split("\t", 2)
                    if len(parts) == 3:
                        add_s, del_s, raw_p = parts
                        norm_p = normalize_repo_path(raw_p)
                        is_bin = add_s == "-" and del_s == "-"
                        if is_bin:
                            numstat_map[norm_p] = (True, None, None)
                        elif add_s.isdigit() and del_s.isdigit():
                            numstat_map[norm_p] = (False, int(add_s), int(del_s))
            if len(tokens) % 2 == 0:
                for status_tok, raw_p in zip(tokens[::2], tokens[1::2], strict=True):
                    norm_p = normalize_repo_path(raw_p)
                    if not norm_p:
                        continue
                    is_bin, add_n, del_n = numstat_map.get(norm_p, (False, None, None))
                    diff_manifest.append(
                        DiffManifestEntry(
                            path=norm_p,
                            change_kind=(status_tok[:1].upper() or "M"),
                            is_binary=is_bin,
                            added_lines=add_n,
                            deleted_lines=del_n,
                        )
                    )
        if diff_manifest:
            changed_files = [entry.path for entry in diff_manifest]
        else:
            names_stdout = run_git(
                ["diff", "--name-only", "--no-renames", "-z", diff_range],
                cwd=worktree_path,
                git_bin=git_bin,
                run_fn=run_fn,
            ).stdout
            changed_files = [
                normalize_repo_path(line) for line in names_stdout.split("\0") if line.strip()
            ]

        if includes_lesson_store(changed_files):
            raise ReviewToolError("Independent review cannot include specs/lessons")

        status_before = run_git(
            ["status", "--porcelain"],
            cwd=worktree_path,
            git_bin=git_bin,
            run_fn=run_fn,
        ).stdout

        def _check_worktree_integrity(*, check_git: bool = True) -> str | None:
            status_now = run_git(
                ["status", "--porcelain"],
                cwd=worktree_path,
                git_bin=git_bin,
                run_fn=run_fn,
                check=check_git,
            ).stdout
            head_now = run_git(
                ["rev-parse", "HEAD"],
                cwd=worktree_path,
                git_bin=git_bin,
                run_fn=run_fn,
                check=check_git,
            ).stdout.strip()
            ro_reasons: list[str] = []
            if status_now != status_before:
                ro_reasons.append(
                    f"Worktree mutated during review: {status_now.strip() or '(status changed)'}"
                )
            if head_now and head_now != pr.head_ref_oid:
                ro_reasons.append(
                    f"Worktree HEAD switched during review: expected `{pr.head_ref_oid}`, "
                    f"got `{head_now}`"
                )
            before_key = f"{pr.head_ref_oid}\n{status_before}"
            after_key = f"{head_now or pr.head_ref_oid}\n{status_now}"
            try:
                assert_readonly_worktree_unchanged(
                    before_key,
                    after_key,
                    label="Protected branch Council review",
                    detail="; ".join(ro_reasons) if ro_reasons else None,
                )
            except ReadOnlyReviewViolationError as err:
                return str(err)
            return None

        try:
            seat_results = execute_council_seats(
                pr=pr,
                worktree_path=worktree_path,
                base_sha=effective_base_sha,
                diff_text=diff_text,
                changed_files=changed_files,
                diff_manifest=diff_manifest,
                charters=selected_charters,
                available_runners=available_runners,
                review_timeout_sec=trusted_config.review_timeout_sec,
                runner_factory=runner_factory,
                trigger=trigger_result.trigger,
                promotion_match=trigger_result.promotion,
                resolved_members=resolved_members,
                member_slots=member_slots,
                max_parallel_seats=effective_max_parallel,
                unavailable_seat_policy=council_cfg.unavailable_seat_policy,
                auto_detect_peer_runner=council_cfg.auto_detect_peer_runner,
                which_fn=which_fn,
                worktree_integrity_check=_check_worktree_integrity,
            )
            integrity_checked_post = True
        except ReadOnlyReviewViolationError as exc:
            integrity_checked_post = True
            read_only_violation = True
            read_only_detail = redact_text(str(exc))
    finally:
        post_exc_violation: str | None = None
        if worktree_created and status_before is not None and not integrity_checked_post:
            try:
                post_exc_violation = _check_worktree_integrity(check_git=False)
            except Exception:
                post_exc_violation = None
        if worktree_created or worktree_path.exists():
            run_git(
                ["worktree", "remove", "--force", str(worktree_path)],
                cwd=repo_root,
                git_bin=git_bin,
                run_fn=run_fn,
                check=False,
            )
        shutil.rmtree(tmp_dir, ignore_errors=True)
        if post_exc_violation is not None:
            raise ReadOnlyReviewViolationError(post_exc_violation)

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

    fresh = fetch_fresh_pr_state(
        pr.number,
        repo_root=repo_root,
        gh_bin=gh_bin,
        run_fn=run_fn,
    )
    if fresh.head_ref_oid != pr.head_ref_oid:
        raise StaleHeadError(
            f"PR #{pr.number} received new commits during review "
            f"(reviewed `{pr.head_ref_oid}`, latest `{fresh.head_ref_oid}`). "
            "Refusing to publish stale review evidence; re-run against the latest commit."
        )
    if fresh.base_ref_name is not None and fresh.base_ref_name != pr.base_ref_name:
        raise StaleHeadError(
            f"PR #{pr.number} base branch changed during review "
            f"(`{pr.base_ref_name}` -> `{fresh.base_ref_name}`). "
            "Refusing to publish review evidence after base retarget."
        )
    if fresh.base_ref_oid != base_sha:
        raise StaleHeadError(
            f"PR #{pr.number} target tip changed ({base_sha} -> {fresh.base_ref_oid})."
        )
    if fresh.head_ref_name is not None and fresh.head_ref_name != pr.head_ref_name:
        raise StaleHeadError(
            f"PR #{pr.number} head branch changed during review "
            f"(`{pr.head_ref_name}` -> `{fresh.head_ref_name}`). "
            "Refusing to publish review evidence after branch change."
        )
    if (
        fresh.is_cross_repository is not None
        and fresh.is_cross_repository != pr.is_cross_repository
    ):
        raise StaleHeadError(
            f"PR #{pr.number} cross-repository status changed during review "
            f"({pr.is_cross_repository} -> {fresh.is_cross_repository}). "
            "Refusing to publish stale review evidence."
        )

    ci_summary = evaluate_status_checks(fresh.status_check_rollup)
    verdict, verdict_reasons = compute_verdict(
        findings=final_findings,
        seat_results=seat_results,
        expected_seats=effective_seats,
        ci_summary=ci_summary,
        pr_body_validation=pr_body_validation,
        hygiene=hygiene,
        read_only_violation=read_only_violation,
    )

    report = render_report(
        CouncilReportData(
            pr=pr,
            reviewed_base_sha=effective_base_sha,
            target_tip_sha=base_sha,
            reviewed_head_sha=pr.head_ref_oid,
            changed_files=changed_files,
            expected_seats=effective_seats,
            seat_results=seat_results,
            findings=final_findings,
            ci_summary=ci_summary,
            pr_body_validation=pr_body_validation,
            hygiene=hygiene,
            read_only_violation=read_only_violation,
            read_only_detail=read_only_detail,
            verdict=verdict,
            verdict_reasons=verdict_reasons,
            trigger=trigger_result.trigger,
            promotion_match=trigger_result.promotion,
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


def _parse_member_json(raw: str) -> CouncilMemberConfig:
    try:
        parsed: Any = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"Invalid JSON for --member: {exc}") from exc
    if not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError("--member must be a JSON object")
    try:
        return CouncilMemberConfig.model_validate(parsed)
    except (ValidationError, ConfigError) as exc:
        raise argparse.ArgumentTypeError(f"Invalid --member configuration: {exc}") from exc


class _TrackExplicitSeatsAction(argparse.Action):
    """Record explicit `--seats` flag while preserving default `args.seats == 3`."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        _ = (parser, option_string)
        setattr(namespace, self.dest, values)
        namespace.seats_explicit = True


def build_arg_parser() -> argparse.ArgumentParser:
    """Build CLI parser supporting protected-branch, Promotion, and heterogeneous `--member`."""
    parser = argparse.ArgumentParser(
        description=(
            "Run a local multi-seat read-only Council PR review for ForgeCruise "
            "protected_branches and Promotion PRs."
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
        action=_TrackExplicitSeatsAction,
        help=(
            f"Number of blind reviewer seats ({MIN_SEATS}..{MAX_SEATS}, default: {DEFAULT_SEATS})."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the rendered Advisory Markdown report locally without posting a PR comment.",
    )
    parser.add_argument(
        "--promotion",
        action="store_true",
        help="Explicitly allow Council review for a Promotion PR targeting a non-protected branch.",
    )
    parser.add_argument(
        "--member",
        dest="members",
        action="append",
        type=_parse_member_json,
        default=None,
        help=(
            "Repeatable JSON Council member override, e.g. "
            '\'{"runner":"antigravity","model":"Gemini Neon","effort":"high"}\'.'
        ),
    )
    parser.add_argument(
        "--workspace",
        type=Path,
        default=None,
        help="Optional ForgeCruise control-plane workspace path.",
    )
    parser.add_argument(
        "--project",
        type=str,
        default=None,
        help="Optional ForgeCruise project ID within a multi-project workspace.",
    )
    parser.set_defaults(seats_explicit=False)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        seats_explicit = bool(getattr(args, "seats_explicit", False))
        kwargs: dict[str, Any] = {
            "pr_number": args.pr,
            "seats": args.seats,
            "dry_run": args.dry_run,
        }
        if not seats_explicit:
            kwargs["seats_explicit"] = False
        if args.promotion:
            kwargs["promotion"] = True
        if args.members:
            kwargs["members"] = args.members
        if args.workspace is not None:
            kwargs["workspace_path"] = args.workspace
        if args.project is not None:
            kwargs["project"] = args.project
        exit_code, report = run_protected_branch_review(**kwargs)
    except ReviewToolError as exc:
        sys.stderr.write(f"Error: {redact_text(str(exc))}\n")
        return exc.exit_code
    sys.stdout.write(report)
    if not report.endswith("\n"):
        sys.stdout.write("\n")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
