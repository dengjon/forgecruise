"""Pure, zero-pollution, fail-closed L0 Solo quality loop and zero-drift `ff-only` lander.

This module implements:
1. `SoloTaskRunner`: frozen-commit quality loop executing
   `Coding -> Commit(head_sha) -> PathGuard -> Existing-Test/Verification-Control Guard ->
    Independent Review(frozen head_sha, 0 Lessons) -> Verify(frozen head_sha, isolated cache) ->
    Stagnation -> Bounded AutoFix`,
   persisting versioned out-of-repo receipts in `SoloStore` with zero L1–L4 mutations.
2. `SoloLander`: fail-closed zero-drift `ff-only` landing (`MERGING -> MERGED(cleanup_pending) ->
   safe_cleanup_worktree`), read-only pinned `diff`, and safe `drop`.
"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import os
import re
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, cast, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator

from forgecruise.config import ConfigError, ReviewPolicyConfig, RunnerKind
from forgecruise.detect import (
    DetectedSoloEnvironment,
    RunnerCapabilities,
    check_python_import_shadowing,
    detect_solo_environment,
    probe_runner_capabilities,
    strip_host_toolchain_env,
)
from forgecruise.engine._helpers import (
    _excerpt,
    _format_local_verify_failure,
    _normalize_verify_failure_fingerprint,
)
from forgecruise.factory import build_runner
from forgecruise.models import (
    CodingRequest,
    CommandExecutionResult,
    ReasoningEffort,
    ReviewCompletionStatus,
    ReviewFinding,
    SpecContract,
    SpecKind,
    SpecStatus,
    utc_now_iso,
    validate_git_branch_name,
    validate_relative_repo_path,
)
from forgecruise.ports import AgentRunner, WorkspaceSandbox
from forgecruise.review import (
    ReadOnlyReviewViolationError,
    ReviewOrchestrator,
    build_issue_ledger,
    evaluate_convergence_progress,
    normalize_finding_fingerprint,
)
from forgecruise.runners._protocol import RunnerExecutionError, RunnerTimeoutError
from forgecruise.runners.mock import MockRunner
from forgecruise.solo_store import (
    SoloGateStatus,
    SoloStore,
    SoloTaskRecord,
    SoloTaskStatus,
    SoloTrustRecord,
    compute_goal_sha256,
    normalize_solo_task_id,
)
from forgecruise.workspace import (
    GitWorktreeSandbox,
    WorkspaceError,
    build_sanitized_env,
    combine_stop_events,
    match_repo_path_rule,
    run_subprocess_bounded,
)

# L0 Solo defaults: never include L1's legacy `"tests/"` default so newly added tests (`A`)
# pass PathGuard (Step 3) and are governed operation-aware in Step 4.
SOLO_DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (
    ".github/",
    ".forgecruise/",
)

# 1:1 aligned with FEAT-025 test integrity patterns plus standard cross-ecosystem test patterns.
SOLO_DEFAULT_TEST_PATHS: tuple[str, ...] = (
    "tests/",
    "test/",
    "**/__tests__/**",
    "**/test_*.py",
    "**/*_test.py",
    "**/*_test.go",
    "web/src/**/*.test.*",
    "**/*.test.*",
    "**/*.spec.*",
)

# 1:1 aligned with FEAT-025 verification control paths plus FEAT-036 explicit control manifests.
SOLO_VERIFICATION_CONTROL_PATHS: tuple[str, ...] = (
    "conftest.py",
    "**/conftest.py",
    "pytest.ini",
    "**/pytest.ini",
    ".pytest.ini",
    "**/.pytest.ini",
    "pyproject.toml",
    "**/pyproject.toml",
    "setup.cfg",
    "**/setup.cfg",
    "tox.ini",
    "**/tox.ini",
    "package.json",
    "**/package.json",
    "Makefile",
    "**/Makefile",
    "GNUmakefile",
    "**/GNUmakefile",
    "vite.config.*",
    "**/vite.config.*",
    "vitest.config.*",
    "**/vitest.config.*",
    "jest.config.*",
    "**/jest.config.*",
    "**/testSetup.*",
    "**/setupTests.*",
)

_SUBPROJECT_VERIFY_MANIFESTS: tuple[str, ...] = (
    "pyproject.toml",
    "pytest.ini",
    ".pytest.ini",
    "setup.cfg",
    "tox.ini",
    "conftest.py",
    "uv.lock",
    "poetry.lock",
    "pdm.lock",
    "Pipfile.lock",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lockb",
    "bun.lock",
    "Makefile",
    "GNUmakefile",
    "makefile",
    "Cargo.toml",
    "Cargo.lock",
    "go.mod",
    "go.sum",
    "vite.config.ts",
    "vite.config.js",
    "vite.config.mjs",
    "vite.config.cjs",
    "vitest.config.ts",
    "vitest.config.js",
    "vitest.config.mjs",
    "vitest.config.cjs",
    "jest.config.ts",
    "jest.config.js",
    "jest.config.mjs",
    "jest.config.cjs",
)

_VERIFY_FINGERPRINT_MANIFESTS: tuple[str, ...] = (
    ".forgecruise/config.yaml",
    *_SUBPROJECT_VERIFY_MANIFESTS,
)

_MAX_FINGERPRINT_FILE_BYTES = 4 * 1024 * 1024
_FINGERPRINT_CHUNK_BYTES = 64 * 1024
_VERIFY_CD_SUBDIR_RE = re.compile(r"(?:^|[(&;|\s])cd\s+(?:'([^']+)'|\"([^\"]+)\"|([^\s&;|()'\"]+))")

DEFAULT_SOLO_CODING_TIMEOUT_SEC = 1800
DEFAULT_SOLO_REVIEW_TIMEOUT_SEC = 900
DEFAULT_SOLO_VERIFY_TIMEOUT_SEC = 300
DEFAULT_SOLO_TOTAL_TIMEOUT_SEC = 3600
DEFAULT_SOLO_MAX_AUTOFIX_ROUNDS = 2
DEFAULT_SOLO_HEARTBEAT_INTERVAL_SEC = 10.0

_PYTHON_VERIFY_RE = re.compile(r"\b(?:pytest|python\d*(?:\.\d+)?|uv|poetry|pdm|pipenv)\b", re.I)

_INFRA_AUTH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:401|403|unauthorized|forbidden|authentication|invalid api key|"
        r"bad credentials|not logged in|login required|expired token)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:not found in path|command not found|no such file or directory|"
        r"missing dependency|executable file not found|unsupported.*flag|"
        r"unrecognized option|unknown option|unknown flag|cli.*incompatible)\b",
        re.IGNORECASE,
    ),
)


class SoloError(RuntimeError):
    """Base error raised by the L0 Solo quality loop and `ff-only` lander."""


class SoloTrustError(SoloError):
    """Raised fail-closed when repo-sourced verify_cmd or auto-approving runner lacks trust."""


class SoloPreconditionError(SoloError):
    """Raised fail-closed when repository, branch, runner, or task preconditions fail."""


class SoloLandingError(SoloError):
    """Raised fail-closed when `SoloLander` refuses to diff, merge, or drop a task."""


@dataclass(frozen=True)
class SoloProgressEvent:
    """Thread-safe lifecycle or heartbeat event emitted by `SoloTaskRunner`."""

    task_id: str
    phase: str
    message: str
    round_num: int = 0
    is_heartbeat: bool = False
    elapsed_ms: int = 0
    status: SoloTaskStatus | None = None
    timestamp: str = field(default_factory=utc_now_iso)


SoloProgressCallback = Callable[[SoloProgressEvent], None]


@runtime_checkable
class SoloSandboxProtocol(WorkspaceSandbox, Protocol):
    """Structural protocol combining `WorkspaceSandbox` with FEAT-052 local-SHA primitives."""

    def resolve_local_branch_sha(self, branch: str) -> str:
        """Resolve strictly local `refs/heads/<branch>` tip SHA."""

    def create_new_worktree(self, task_id: str, branch_name: str, base_sha: str) -> Path:
        """Create a new isolated worktree via `-b` (never `-B`), failing closed on conflicts."""

    def is_local_ancestor(self, ancestor_sha: str, base_branch: str) -> bool:
        """Return True if `ancestor_sha` is an ancestor of local `refs/heads/<base_branch>`."""

    def get_diff_name_status(
        self, worktree_path: Path, base_sha: str, head_sha: str
    ) -> list[tuple[str, str]]:
        """Return pinned `(status, path)` pairs from `diff --name-status --no-renames -z`."""

    def get_patch_between(
        self,
        worktree_path: Path,
        base_sha: str,
        head_sha: str,
        *,
        stat: bool = False,
    ) -> str:
        """Return deterministic binary/full-index patch (or `--stat`) for `base_sha..head_sha`."""

    def clean_untracked_worktree_artifacts(self, worktree_path: Path) -> None:
        """Safely remove untracked verify artifacts without touching tracked files or hooks."""

    def check_local_ff_landing_preconditions(
        self,
        *,
        base_branch: str,
        expected_base_sha: str,
        branch_name: str,
        expected_head_sha: str,
    ) -> tuple[bool, str]:
        """Verify zero-drift, clean-tree, zero-collision preconditions for local ff-only landing."""

    def execute_local_ff_merge(
        self,
        *,
        base_branch: str,
        expected_base_sha: str,
        expected_head_sha: str,
    ) -> str:
        """Execute fail-closed `merge --ff-only --no-overwrite-ignore` under per-branch lock."""

    def safe_cleanup_worktree(
        self,
        worktree_path: Path,
        *,
        expected_root: Path,
        expected_branch: str,
        expected_head_sha: str,
        allow_dirty: bool = False,
    ) -> None:
        """Verify direct-child registration, branch, and state before `git worktree remove`."""

    def delete_local_branch(self, branch_name: str, *, force: bool = False) -> None:
        """Delete local `branch_name` under `repo_locks.git_admin()` (`-d` unless `force=True`)."""


class SoloBudgets(BaseModel):
    """Per-stage and total wall-clock budgets and autofix cap for a Solo task."""

    model_config = ConfigDict(extra="forbid")

    coding_timeout_sec: int = Field(default=DEFAULT_SOLO_CODING_TIMEOUT_SEC, ge=1, le=7200)
    review_timeout_sec: int = Field(default=DEFAULT_SOLO_REVIEW_TIMEOUT_SEC, ge=1, le=7200)
    verify_timeout_sec: int = Field(default=DEFAULT_SOLO_VERIFY_TIMEOUT_SEC, ge=1, le=7200)
    total_timeout_sec: int = Field(default=DEFAULT_SOLO_TOTAL_TIMEOUT_SEC, ge=1, le=28800)
    max_autofix_rounds: int = Field(default=DEFAULT_SOLO_MAX_AUTOFIX_ROUNDS, ge=0, le=10)
    heartbeat_interval_sec: float = Field(
        default=DEFAULT_SOLO_HEARTBEAT_INTERVAL_SEC, ge=0.0, le=300.0
    )

    def to_receipt_dict(self) -> dict[str, int | float | str | bool | None]:
        """Return compact persisted budget summary for `SoloTaskRecord.budgets`."""
        return {
            "coding_timeout_sec": self.coding_timeout_sec,
            "review_timeout_sec": self.review_timeout_sec,
            "verify_timeout_sec": self.verify_timeout_sec,
            "total_timeout_sec": self.total_timeout_sec,
            "max_autofix_rounds": self.max_autofix_rounds,
        }


class SoloRunRequest(BaseModel):
    """Validated input contract for executing one L0 Solo quality loop run."""

    model_config = ConfigDict(extra="forbid")

    goal: str = Field(min_length=1)
    title: str | None = None
    base_branch: str | None = None
    coding_runner: str | None = None
    review_runner: str | None = None
    coding_model: str | None = None
    coding_effort: ReasoningEffort | None = None
    review_model: str | None = None
    review_effort: ReasoningEffort | None = None
    verify_cmd: str | None = None
    verify_cmd_source: str | None = None
    skip_verify: bool = False
    skip_review: bool = False
    use_detected_verify: bool = False
    allowed_paths: list[str] = Field(default_factory=list)
    protect_paths: list[str] = Field(default_factory=list)
    authorized_protected_paths: list[str] = Field(default_factory=list)
    budgets: SoloBudgets = Field(default_factory=SoloBudgets)
    trust_record: SoloTrustRecord | None = None
    require_trust_record: bool = False
    explicit_runner_consent: bool = False
    review_policy: ReviewPolicyConfig | None = None

    @field_validator("goal")
    @classmethod
    def _validate_goal(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Solo goal cannot be empty or whitespace")
        return cleaned

    @field_validator(
        "title",
        "coding_runner",
        "review_runner",
        "coding_model",
        "review_model",
        "verify_cmd",
        "verify_cmd_source",
    )
    @classmethod
    def _validate_optional_str(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("base_branch")
    @classmethod
    def _validate_base_branch(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        return validate_git_branch_name(cleaned, field_name="base_branch")

    @field_validator("allowed_paths", "protect_paths", "authorized_protected_paths")
    @classmethod
    def _validate_paths(cls, values: list[str]) -> list[str]:
        return [validate_relative_repo_path(item) for item in values]


@dataclass(frozen=True)
class ExistingTestGuardResult:
    """Deterministic operation-aware classification of test and verification control files."""

    passed: bool
    added_test_files: list[str]
    touched_existing_test_files: list[str]
    verification_control_files: list[str]
    unauthorized_existing_test_files: list[str]
    unauthorized_verification_control_files: list[str]
    reason: str = ""


def _normalize_runner_name(raw: str | RunnerKind | None) -> str | None:
    if raw is None:
        return None
    text = raw.value if isinstance(raw, RunnerKind) else str(raw)
    cleaned = text.strip().lower()
    if not cleaned:
        return None
    if cleaned == "agy":
        return RunnerKind.ANTIGRAVITY.value
    return cleaned


def _infer_runner_name(runner: AgentRunner | None, explicit_name: str | None) -> str | None:
    normalized = _normalize_runner_name(explicit_name)
    if normalized is not None:
        return normalized
    if runner is None:
        return None
    if isinstance(runner, MockRunner):
        return RunnerKind.MOCK.value
    attr = getattr(runner, "runner_kind", None)
    if isinstance(attr, RunnerKind):
        return attr.value
    if isinstance(attr, str) and attr.strip():
        return _normalize_runner_name(attr)
    return type(runner).__name__.lower()


def _default_title_from_goal(goal: str) -> str:
    first_line = next((line.strip() for line in goal.splitlines() if line.strip()), goal.strip())
    cleaned = first_line.lstrip("#").strip() or "Solo task"
    if len(cleaned) <= 120:
        return cleaned
    return f"{cleaned[:117]}..."


def _has_symlink_component(root: Path, rel_path: str) -> bool:
    """Return True if any path segment of `rel_path` beneath `root` is a symlink."""
    cur = root
    for part in Path(rel_path).parts:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode):
            return True
    return False


def _collect_verify_fingerprint_paths(
    verify_cmd: str,
    verify_cmd_source: str,
) -> list[str]:
    """Collect deduplicated repo-relative manifest paths (root + subprojects) to fingerprint."""
    candidates: set[str] = set(_VERIFY_FINGERPRINT_MANIFESTS)
    subproject_dirs: set[str] = set()

    cleaned_source = verify_cmd_source.strip()
    if cleaned_source and cleaned_source not in {"none", "cli", "config"}:
        body = (
            cleaned_source[len("auto:") :].strip()
            if cleaned_source.startswith("auto:")
            else cleaned_source
        )
        for raw_part in body.split("+"):
            token = raw_part.strip()
            if not token or "\0" in token:
                continue
            try:
                rel = validate_relative_repo_path(token).rstrip("/")
            except ValueError:
                continue
            if not rel:
                continue
            candidates.add(rel)
            rel_parent = Path(rel).parent.as_posix()
            if rel_parent not in {"", "."}:
                subproject_dirs.add(rel_parent)

    for match in _VERIFY_CD_SUBDIR_RE.finditer(verify_cmd):
        raw_dir = (match.group(1) or match.group(2) or match.group(3) or "").strip()
        if not raw_dir or "\0" in raw_dir or raw_dir in {".", "-"}:
            continue
        try:
            rel_dir = validate_relative_repo_path(raw_dir).rstrip("/")
        except ValueError:
            continue
        if rel_dir and rel_dir != ".":
            subproject_dirs.add(rel_dir)

    for sub_dir in subproject_dirs:
        for sibling in _SUBPROJECT_VERIFY_MANIFESTS:
            candidates.add(f"{sub_dir}/{sibling}")

    return sorted(candidates)


def compute_verify_config_fingerprint(
    repo_root: Path,
    verify_cmd: str | None,
    verify_cmd_source: str = "none",
) -> str:
    """Compute a deterministic SHA-256 fingerprint over `verify_cmd`, source, and repo manifests."""
    cleaned_cmd = (verify_cmd or "").strip()
    if not cleaned_cmd:
        return ""
    resolved_root = repo_root.resolve()
    hasher = hashlib.sha256()
    hasher.update(f"source:{verify_cmd_source.strip()}\0".encode())
    hasher.update(f"cmd:{cleaned_cmd}\0".encode())

    for rel in _collect_verify_fingerprint_paths(cleaned_cmd, verify_cmd_source):
        if _has_symlink_component(resolved_root, rel):
            continue
        candidate = resolved_root / rel
        try:
            st = os.lstat(candidate)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            continue
        try:
            resolved = candidate.resolve()
            if not resolved.is_relative_to(resolved_root):
                continue
            if st.st_size <= _MAX_FINGERPRINT_FILE_BYTES:
                with resolved.open("rb") as fh:
                    hasher.update(f"file:{rel}\0".encode())
                    while True:
                        chunk = fh.read(_FINGERPRINT_CHUNK_BYTES)
                        if not chunk:
                            break
                        hasher.update(chunk)
                    hasher.update(b"\0")
            else:
                sample_bytes = min(_FINGERPRINT_CHUNK_BYTES * 4, st.st_size)
                with resolved.open("rb") as fh:
                    head_chunk = fh.read(sample_bytes)
                    fh.seek(max(0, st.st_size - sample_bytes))
                    tail_chunk = fh.read(sample_bytes)
                hasher.update(f"file-oversized:{rel}:{st.st_size}\0".encode())
                hasher.update(head_chunk)
                hasher.update(b"\0")
                hasher.update(tail_chunk)
                hasher.update(b"\0")
        except OSError:
            continue

    return hasher.hexdigest()


def build_solo_trust_record(
    store: SoloStore,
    *,
    coding_runner: str,
    review_runner: str | None,
    verify_cmd: str | None,
    verify_cmd_source: str = "none",
    repo_root: Path | None = None,
) -> SoloTrustRecord:
    """Build a canonical `SoloTrustRecord` matching `store` and current repo verification config."""
    effective_root = (repo_root or store.repo_root).resolve()
    cleaned_cmd = (verify_cmd or "").strip() or None
    effective_source = verify_cmd_source.strip() if cleaned_cmd else "none"
    fingerprint = compute_verify_config_fingerprint(effective_root, cleaned_cmd, effective_source)
    return SoloTrustRecord(
        repo_common_dir=str(store.repo_common_dir),
        verify_cmd_source=effective_source,
        verify_cmd=cleaned_cmd,
        verify_config_fingerprint=fingerprint,
        coding_runner=_normalize_runner_name(coding_runner) or coding_runner.strip(),
        review_runner=_normalize_runner_name(review_runner),
    )


def evaluate_existing_test_and_control_guard(
    name_status_entries: Sequence[tuple[str, str]],
    *,
    authorized_protected_paths: Sequence[str] = (),
    test_paths: Sequence[str] = SOLO_DEFAULT_TEST_PATHS,
    verification_control_paths: Sequence[str] = SOLO_VERIFICATION_CONTROL_PATHS,
) -> ExistingTestGuardResult:
    """Evaluate Step 4 operation-aware test & verification-control tamper guard (FEAT-025 aligned).

    - Verification control files (any status `A`/`M`/`D`/`T`): blocked unless explicitly
      authorized via `authorized_protected_paths`.
    - Newly added test files (`A`): allowed and recorded in `added_test_files`.
    - Modified or deleted (`M`/`D`/non-`A`) existing test files: blocked unless explicitly
      authorized via `authorized_protected_paths`.
    """
    added_tests: set[str] = set()
    touched_existing_tests: set[str] = set()
    verif_controls: set[str] = set()
    unauth_existing_tests: set[str] = set()
    unauth_verif_controls: set[str] = set()

    for raw_status, raw_path in name_status_entries:
        status_code = raw_status.strip().upper()[:1] or "M"
        rel_path = raw_path.strip()
        if not rel_path:
            continue
        is_authorized = any(
            match_repo_path_rule(rel_path, rule) for rule in authorized_protected_paths
        )

        # Check verification control files FIRST so e.g. `tests/conftest.py` is governed as a
        # verification control file rather than a newly added test file.
        is_verif_control = any(
            match_repo_path_rule(rel_path, rule, case_insensitive=True)
            for rule in verification_control_paths
        )
        if is_verif_control:
            verif_controls.add(rel_path)
            if not is_authorized:
                unauth_verif_controls.add(rel_path)
            continue

        is_test_file = any(
            match_repo_path_rule(rel_path, rule, case_insensitive=True) for rule in test_paths
        )
        if is_test_file:
            if status_code == "A":
                added_tests.add(rel_path)
            else:
                touched_existing_tests.add(rel_path)
                if not is_authorized:
                    unauth_existing_tests.add(rel_path)

    reasons: list[str] = []
    if unauth_verif_controls:
        joined = ", ".join(sorted(unauth_verif_controls))
        reasons.append(
            "Modified or added verification control file(s) without authorization: "
            f"{joined} (authorize explicitly via --authorize-protected if intentional)"
        )
    if unauth_existing_tests:
        joined = ", ".join(sorted(unauth_existing_tests))
        reasons.append(
            "Modified or deleted existing test file(s) without authorization: "
            f"{joined} (authorize explicitly via --authorize-protected if intentional)"
        )

    passed = not unauth_verif_controls and not unauth_existing_tests
    return ExistingTestGuardResult(
        passed=passed,
        added_test_files=sorted(added_tests),
        touched_existing_test_files=sorted(touched_existing_tests),
        verification_control_files=sorted(verif_controls),
        unauthorized_existing_test_files=sorted(unauth_existing_tests),
        unauthorized_verification_control_files=sorted(unauth_verif_controls),
        reason="; ".join(reasons),
    )


def _merge_protected_paths(
    *,
    explicit_config_protected: Sequence[str] | None,
    extra_protect_paths: Sequence[str],
) -> list[str]:
    """Assemble effective L0 Solo `protected_paths` without hydrating L1's legacy `tests/`."""
    merged: list[str] = []
    seen: set[str] = set()
    sources: list[Sequence[str]] = [SOLO_DEFAULT_PROTECTED_PATHS]
    if explicit_config_protected is not None:
        sources.append(explicit_config_protected)
    sources.append(extra_protect_paths)
    for group in sources:
        for raw in group:
            norm = validate_relative_repo_path(raw)
            key = norm.casefold()
            if key not in seen:
                seen.add(key)
                merged.append(norm)
    return merged


def _classify_coding_failure_reason(
    exc: BaseException,
    *,
    cancelled: bool,
    stage_timed_out: bool,
    total_timed_out: bool,
    coding_timeout_sec: int,
    total_timeout_sec: int,
) -> str:
    if cancelled:
        return "Solo task cancelled by stop_event during coding."
    if total_timed_out:
        return f"Solo task exceeded total wall-clock budget ({total_timeout_sec}s) during coding."
    if stage_timed_out or isinstance(exc, RunnerTimeoutError):
        return (
            f"Coding stage timed out ({coding_timeout_sec}s limit): {_excerpt(str(exc), limit=300)}"
        )
    detail = str(exc).strip() or type(exc).__name__
    if isinstance(exc, (FileNotFoundError, PermissionError, OSError)) or any(
        pat.search(detail) for pat in _INFRA_AUTH_PATTERNS
    ):
        return (
            "Coding aborted due to runner infrastructure, CLI, missing-dependency, or "
            f"authentication error (autofix rounds preserved): {_excerpt(detail, limit=400)}"
        )
    return f"Coding execution failed (autofix rounds preserved): {_excerpt(detail, limit=400)}"


def _ensure_dir_owner_rwx(directory: Path) -> None:
    """Restore owner `rwx` (`0o700`) on a non-symlink directory (never following symlinks)."""
    st = os.lstat(directory)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return
    current_mode = stat.S_IMODE(st.st_mode)
    desired_mode = current_mode | 0o700
    if desired_mode != current_mode:
        os.chmod(directory, desired_mode)


def _safe_remove_cache_tree(
    cache_dir: Path,
    *,
    expected_parent: Path,
    forbidden_roots: Sequence[Path],
) -> None:
    """Safely remove a per-task cache directory without blind `shutil.rmtree` or symlink escape."""
    try:
        st = os.lstat(cache_dir)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SoloLandingError(
            f"Failed to inspect task cache directory {cache_dir}: {exc}"
        ) from exc

    if stat.S_ISLNK(st.st_mode):
        raise SoloLandingError(f"Refusing to remove symlinked task cache path: {cache_dir}")
    if not stat.S_ISDIR(st.st_mode):
        raise SoloLandingError(f"Expected directory for task cache, found non-dir: {cache_dir}")

    resolved_parent = expected_parent.resolve()
    resolved_cache = cache_dir.resolve()
    if resolved_cache.parent != resolved_parent:
        raise SoloLandingError(
            f"Refusing to remove cache directory {resolved_cache}: "
            f"not a direct child of {resolved_parent}"
        )
    for forbidden in forbidden_roots:
        resolved_forbidden = forbidden.resolve()
        if resolved_cache == resolved_forbidden or resolved_cache.is_relative_to(
            resolved_forbidden
        ):
            raise SoloLandingError(
                f"Refusing to remove cache directory inside repository root: {resolved_cache}"
            )

    # Restore owner rwx (0o700) top-down on non-symlink directories so read-only caches
    # such as Go's GOMODCACHE (0o555) can be traversed and unlinked cleanly.
    dir_stack: list[Path] = [resolved_cache]
    while dir_stack:
        cur_dir = dir_stack.pop()
        _ensure_dir_owner_rwx(cur_dir)
        with os.scandir(cur_dir) as entries:
            for entry in entries:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    dir_stack.append(Path(entry.path))

    for dirpath, dirnames, filenames in os.walk(resolved_cache, topdown=False, followlinks=False):
        cur_dir = Path(dirpath)
        for fname in filenames:
            fpath = cur_dir / fname
            os.unlink(fpath)
        for dname in dirnames:
            dpath = cur_dir / dname
            if dpath.is_symlink():
                os.unlink(dpath)
            else:
                os.rmdir(dpath)
    os.rmdir(resolved_cache)


def _call_coding_with_optional_stop_event(
    runner: AgentRunner,
    request: CodingRequest,
    *,
    stop_event: threading.Event | None,
) -> Any:
    if stop_event is not None:
        try:
            sig = inspect.signature(runner.run_coding)
            if "stop_event" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                return runner.run_coding(request, [], stop_event=stop_event)
        except (TypeError, ValueError):
            pass
    return runner.run_coding(request, [])


def _call_verify_with_optional_kwargs(
    sandbox: SoloSandboxProtocol,
    worktree_path: Path,
    verify_cmd: str,
    *,
    stop_event: threading.Event | None,
    cache_dir: Path | None,
) -> CommandExecutionResult:
    kwargs: dict[str, Any] = {}
    try:
        sig = inspect.signature(sandbox.run_verify)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if stop_event is not None and (has_var_kw or "stop_event" in sig.parameters):
            kwargs["stop_event"] = stop_event
        if cache_dir is not None and (has_var_kw or "cache_dir" in sig.parameters):
            kwargs["cache_dir"] = cache_dir
    except (TypeError, ValueError):
        if stop_event is not None:
            kwargs["stop_event"] = stop_event
        if cache_dir is not None:
            kwargs["cache_dir"] = cache_dir
    return sandbox.run_verify(worktree_path, verify_cmd, **kwargs)


class _ProgressEmitter:
    """Thread-safe progress and background heartbeat dispatcher."""

    def __init__(
        self,
        *,
        task_id: str,
        callback: SoloProgressCallback | None,
        start_monotonic: float,
        heartbeat_interval_sec: float,
    ) -> None:
        self._task_id = task_id
        self._callback = callback
        self._start = start_monotonic
        self._heartbeat_interval = heartbeat_interval_sec
        self._lock = threading.Lock()
        self._phase = "init"
        self._round_num = 0
        self._hb_stop = threading.Event()
        self._hb_thread: threading.Thread | None = None

    def start(self) -> None:
        if self._callback is None or self._heartbeat_interval <= 0:
            return
        self._hb_thread = threading.Thread(
            target=self._heartbeat_loop,
            name=f"solo-heartbeat-{self._task_id}",
            daemon=True,
        )
        self._hb_thread.start()

    def stop(self) -> None:
        self._hb_stop.set()
        if self._hb_thread is not None and self._hb_thread.is_alive():
            self._hb_thread.join(timeout=1.0)

    def emit(
        self,
        phase: str,
        message: str,
        *,
        round_num: int | None = None,
        status: SoloTaskStatus | None = None,
        is_heartbeat: bool = False,
    ) -> None:
        with self._lock:
            if not is_heartbeat:
                self._phase = phase
                if round_num is not None:
                    self._round_num = round_num
            if self._callback is None:
                return
            event = SoloProgressEvent(
                task_id=self._task_id,
                phase=phase,
                message=message,
                round_num=self._round_num if round_num is None else round_num,
                is_heartbeat=is_heartbeat,
                elapsed_ms=max(0, int((time.monotonic() - self._start) * 1000)),
                status=status,
            )
            with contextlib.suppress(Exception):
                self._callback(event)

    def _heartbeat_loop(self) -> None:
        while not self._hb_stop.wait(self._heartbeat_interval):
            with self._lock:
                phase = self._phase
                round_num = self._round_num
            self.emit(
                phase,
                f"Heartbeat: {self._task_id} active in {phase} (round {round_num}).",
                round_num=round_num,
                is_heartbeat=True,
            )


class _CompatSoloSandboxAdapter:
    """Thin fallback adapter used ONLY when `GitWorktreeSandbox` lacks FEAT-052 methods.

    When running on post-FEAT-052 `GitWorktreeSandbox` (e.g. `feat/solo-core-mvp` / `master`),
    `_ensure_solo_sandbox()` returns the sandbox directly without ever instantiating this class.
    """

    def __init__(self, inner: GitWorktreeSandbox) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    @staticmethod
    def _validate_rev(rev: str, label: str) -> str:
        cleaned = rev.strip()
        if (
            not cleaned
            or cleaned.startswith("-")
            or ".." in cleaned
            or "\x00" in cleaned
            or any(ch.isspace() for ch in cleaned)
        ):
            raise WorkspaceError(f"Invalid {label}: {rev!r}")
        return cleaned

    @staticmethod
    def _validate_branch_token(branch: str, label: str) -> str:
        cleaned = branch.strip()
        if (
            not cleaned
            or cleaned.startswith("-")
            or "\x00" in cleaned
            or any(ch.isspace() for ch in cleaned)
        ):
            raise WorkspaceError(f"Invalid {label}: {branch!r}")
        return cleaned

    def _list_worktrees(self, *, check: bool = False) -> list[tuple[Path, str | None]]:
        proc = self._inner._run_git(["worktree", "list", "--porcelain"], check=check)
        if proc.returncode != 0:
            return []
        entries: list[tuple[Path, str | None]] = []
        current_path: Path | None = None
        current_branch: str | None = None
        for raw_line in proc.stdout.splitlines():
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                if current_path is not None:
                    entries.append((current_path, current_branch))
                    current_path = None
                    current_branch = None
                continue
            if line.startswith("worktree "):
                if current_path is not None:
                    entries.append((current_path, current_branch))
                current_path = Path(line[len("worktree ") :])
                current_branch = None
            elif line.startswith("branch "):
                current_branch = line[len("branch ") :].strip()
        if current_path is not None:
            entries.append((current_path, current_branch))
        return entries

    def resolve_local_branch_sha(self, branch: str) -> str:
        cleaned = self._validate_branch_token(branch, "local branch name")
        proc = self._inner._run_git(
            ["rev-parse", "--verify", f"refs/heads/{cleaned}^{{commit}}"],
            check=False,
        )
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise WorkspaceError(
                f"Local branch {cleaned!r} does not exist in {self._inner.repo_root}: {detail}"
            )
        return proc.stdout.strip()

    def create_new_worktree(self, task_id: str, branch_name: str, base_sha: str) -> Path:
        cleaned_id = task_id.strip()
        if (
            not cleaned_id
            or cleaned_id in {".", ".."}
            or "/" in cleaned_id
            or "\\" in cleaned_id
            or "\x00" in cleaned_id
        ):
            raise WorkspaceError(f"Invalid task_id for worktree creation: {task_id!r}")
        cleaned_branch = self._validate_branch_token(branch_name, "branch_name")
        cleaned_base = self._validate_rev(base_sha, "base_sha")
        with self._inner.repo_locks.git_admin():
            if self._inner.worktrees_root.is_symlink():
                raise WorkspaceError(
                    "Refusing to create worktree under symlinked root: "
                    f"{self._inner.worktrees_root}"
                )
            self._inner.worktrees_root.mkdir(parents=True, exist_ok=True)
            resolved_root = self._inner.worktrees_root.resolve(strict=True)
            wt_path = self._inner.worktree_path_for(cleaned_id)
            if wt_path.parent.resolve() != resolved_root:
                raise WorkspaceError(
                    f"Worktree path {wt_path} escapes configured root {resolved_root}"
                )
            if wt_path.is_symlink() or wt_path.exists():
                raise WorkspaceError(f"Refusing to overwrite existing worktree path: {wt_path}")
            if (
                self._inner._run_git(
                    ["rev-parse", "--verify", f"refs/heads/{cleaned_branch}"], check=False
                ).returncode
                == 0
            ):
                raise WorkspaceError(
                    f"Refusing to overwrite existing local branch {cleaned_branch!r}"
                )
            self._inner._run_git(
                ["rev-parse", "--verify", f"{cleaned_base}^{{commit}}"], check=True
            )
            self._inner._run_git(
                ["worktree", "add", "-b", cleaned_branch, "--", str(wt_path), cleaned_base],
                check=True,
            )
            return wt_path

    def is_local_ancestor(self, ancestor_sha: str, base_branch: str) -> bool:
        try:
            cleaned_sha = self._validate_rev(ancestor_sha, "ancestor_sha")
            cleaned_branch = self._validate_branch_token(base_branch, "base_branch")
        except WorkspaceError:
            return False
        proc = self._inner._run_git(
            ["merge-base", "--is-ancestor", cleaned_sha, f"refs/heads/{cleaned_branch}"],
            check=False,
        )
        return proc.returncode == 0

    def get_diff_name_status(
        self, worktree_path: Path, base_sha: str, head_sha: str
    ) -> list[tuple[str, str]]:
        cleaned_base = self._validate_rev(base_sha, "base_sha")
        cleaned_head = self._validate_rev(head_sha, "head_sha")
        proc = self._inner._run_git(
            [
                "diff",
                "--no-color",
                "--name-status",
                "--no-renames",
                "-z",
                f"{cleaned_base}..{cleaned_head}",
                "--",
            ],
            cwd=worktree_path,
        )
        tokens = proc.stdout.split("\x00")
        if tokens and tokens[-1] == "":
            tokens.pop()
        if len(tokens) % 2 != 0:
            raise WorkspaceError("Malformed git diff --name-status --no-renames -z output")
        entries: list[tuple[str, str]] = []
        for raw_status, raw_path in zip(tokens[::2], tokens[1::2], strict=True):
            status_code = raw_status.strip().upper()[:1]
            norm_path = validate_relative_repo_path(raw_path)
            entries.append((status_code, norm_path))
        entries.sort(key=lambda item: (item[1], item[0]))
        return entries

    def get_patch_between(
        self,
        worktree_path: Path,
        base_sha: str,
        head_sha: str,
        *,
        stat: bool = False,
    ) -> str:
        cleaned_base = self._validate_rev(base_sha, "base_sha")
        cleaned_head = self._validate_rev(head_sha, "head_sha")
        rev_range = f"{cleaned_base}..{cleaned_head}"
        args = (
            ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "--stat", rev_range, "--"]
            if stat
            else [
                "diff",
                "--no-color",
                "--binary",
                "--full-index",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                "--submodule=short",
                rev_range,
                "--",
            ]
        )
        return self._inner._run_git(args, cwd=worktree_path, preserve_newlines=True).stdout

    def clean_untracked_worktree_artifacts(self, worktree_path: Path) -> None:
        if worktree_path.is_symlink():
            raise WorkspaceError(f"Refusing to clean symlinked worktree path: {worktree_path}")
        resolved_wt = worktree_path.resolve(strict=True)
        if resolved_wt == self._inner.repo_root.resolve():
            raise WorkspaceError("Refusing to clean primary checkout")
        registered = any(
            entry.resolve() == resolved_wt
            for entry, _ in self._list_worktrees(check=True)
            if entry.exists()
        )
        if not registered:
            raise WorkspaceError(f"Refusing to clean unregistered worktree path: {resolved_wt}")
        self._inner._run_git(["clean", "-fdx"], cwd=resolved_wt, check=True)

    def _find_collisions(self, base_sha: str, head_sha: str) -> list[str]:
        raw_diff = self.get_diff_name_status(self._inner.repo_root, base_sha, head_sha)
        if not raw_diff:
            return []
        incoming = [path for _, path in raw_diff]
        collisions: set[str] = set()
        proc = self._inner._run_git(
            ["--literal-pathspecs", "ls-files", "--others", "-z", "--", *incoming],
            cwd=self._inner.repo_root,
            check=True,
        )
        collisions.update(item for item in proc.stdout.split("\x00") if item)
        for status_code, rel in raw_diff:
            if status_code == "A":
                full = self._inner.repo_root / rel
                if os.path.isdir(full) and not os.path.islink(full):
                    tracked = self._inner._run_git(
                        ["--literal-pathspecs", "ls-files", "-z", "--", rel],
                        cwd=self._inner.repo_root,
                        check=True,
                    ).stdout
                    if not tracked:
                        collisions.add(rel)
        return sorted(collisions)

    def check_local_ff_landing_preconditions(
        self,
        *,
        base_branch: str,
        expected_base_sha: str,
        branch_name: str | None,
        expected_head_sha: str,
    ) -> tuple[bool, str]:
        try:
            cleaned_base = self._validate_branch_token(base_branch, "base_branch")
            cleaned_base_sha = self._validate_rev(expected_base_sha, "expected_base_sha")
            cleaned_head_sha = self._validate_rev(expected_head_sha, "expected_head_sha")
            cleaned_branch = (
                self._validate_branch_token(branch_name, "branch_name")
                if branch_name is not None
                else None
            )
        except WorkspaceError as exc:
            return False, str(exc)

        git_dir_proc = self._inner._run_git(
            ["rev-parse", "--git-dir"], cwd=self._inner.repo_root, check=False
        )
        if git_dir_proc.returncode != 0 or not git_dir_proc.stdout.strip():
            return False, "Failed to resolve Git directory for primary checkout."
        raw_gd = Path(git_dir_proc.stdout.strip())
        git_dir = raw_gd if raw_gd.is_absolute() else (self._inner.repo_root / raw_gd)
        markers = (
            "MERGE_HEAD",
            "REBASE_HEAD",
            "CHERRY_PICK_HEAD",
            "REVERT_HEAD",
            "BISECT_LOG",
            "rebase-merge",
            "rebase-apply",
        )
        active_ops = [m for m in markers if os.path.lexists(git_dir / m)]
        if active_ops:
            return False, f"In-progress Git operation detected ({', '.join(active_ops)})."

        sym_proc = self._inner._run_git(
            ["symbolic-ref", "--quiet", "HEAD"], cwd=self._inner.repo_root, check=False
        )
        expected_ref = f"refs/heads/{cleaned_base}"
        if sym_proc.returncode != 0 or sym_proc.stdout.strip() != expected_ref:
            return (
                False,
                f"Primary checkout is not on expected branch {expected_ref!r} "
                f"(found {sym_proc.stdout.strip() or 'detached HEAD'!r}).",
            )
        try:
            actual_base = self.resolve_local_branch_sha(cleaned_base)
        except WorkspaceError as exc:
            return False, str(exc)
        if actual_base != cleaned_base_sha:
            return (
                False,
                f"Base branch {cleaned_base!r} drifted: expected {cleaned_base_sha}, "
                f"found {actual_base}.",
            )
        if cleaned_branch is not None:
            try:
                actual_cand = self.resolve_local_branch_sha(cleaned_branch)
            except WorkspaceError as exc:
                return False, str(exc)
            if actual_cand != cleaned_head_sha:
                return (
                    False,
                    f"Candidate branch {cleaned_branch!r} SHA mismatch: expected "
                    f"{cleaned_head_sha}, found {actual_cand}.",
                )
        anc = self._inner._run_git(
            ["merge-base", "--is-ancestor", cleaned_base_sha, cleaned_head_sha],
            cwd=self._inner.repo_root,
            check=False,
        )
        if anc.returncode != 0:
            return (
                False,
                f"Cannot fast-forward: {cleaned_base_sha} is not an ancestor "
                f"of {cleaned_head_sha}.",
            )

        tracked = self._inner._run_git(
            ["status", "--porcelain", "--untracked-files=no"],
            cwd=self._inner.repo_root,
            check=True,
        ).stdout
        if tracked:
            return False, "Primary checkout has uncommitted staged or unstaged changes."

        collisions = self._find_collisions(cleaned_base_sha, cleaned_head_sha)
        if collisions:
            joined = ", ".join(collisions)
            return (
                False,
                f"Untracked or ignored file collision(s) would be overwritten: {joined}",
            )
        return True, ""

    def execute_local_ff_merge(
        self,
        *,
        base_branch: str,
        expected_base_sha: str,
        expected_head_sha: str,
    ) -> str:
        cleaned_base = self._validate_branch_token(base_branch, "base_branch")
        cleaned_base_sha = self._validate_rev(expected_base_sha, "expected_base_sha")
        cleaned_head_sha = self._validate_rev(expected_head_sha, "expected_head_sha")
        with self._inner.repo_locks.merge_branch(cleaned_base):
            ok, reason = self.check_local_ff_landing_preconditions(
                base_branch=cleaned_base,
                expected_base_sha=cleaned_base_sha,
                branch_name=None,
                expected_head_sha=cleaned_head_sha,
            )
            if not ok:
                raise WorkspaceError(f"Refusing local ff-only merge: {reason}")
            self._inner._run_git(
                ["merge", "--ff-only", "--no-overwrite-ignore", cleaned_head_sha],
                cwd=self._inner.repo_root,
                check=True,
            )
            landed = self.resolve_local_branch_sha(cleaned_base)
            if landed != cleaned_head_sha:
                raise WorkspaceError(
                    f"Unexpected post-merge SHA on {cleaned_base!r}: {landed} != {cleaned_head_sha}"
                )
            return landed

    def run_verify(
        self,
        worktree_path: Path,
        verify_cmd: str,
        *,
        stop_event: threading.Event | None = None,
        cache_dir: Path | None = None,
    ) -> CommandExecutionResult:
        if cache_dir is None:
            return self._inner.run_verify(worktree_path, verify_cmd, stop_event=stop_event)
        if cache_dir.is_symlink():
            raise WorkspaceError(f"Refusing to use symlinked cache_dir: {cache_dir}")
        cache_dir.mkdir(parents=True, exist_ok=True)
        resolved_cache = cache_dir.resolve(strict=True)
        cache_overrides: dict[str, str] = {}
        for key, sub_name in (
            ("XDG_CACHE_HOME", "xdg"),
            ("PIP_CACHE_DIR", "pip"),
            ("GOCACHE", "go-build"),
            ("GOMODCACHE", "go-mod"),
            ("CARGO_HOME", "cargo"),
        ):
            sub_path = resolved_cache / sub_name
            if sub_path.is_symlink():
                raise WorkspaceError(f"Refusing to use symlinked cache subdir: {sub_path}")
            sub_path.mkdir(parents=True, exist_ok=True)
            cache_overrides[key] = str(sub_path.resolve(strict=True))
        extra_env: dict[str, str] = {
            "FORGECRUISE_WORKTREE_DIR": str(worktree_path),
            "FORGECRUISE_REPO_DIR": str(self._inner.repo_root),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        if self._inner.state_dir is not None:
            extra_env["FORGECRUISE_STATE_DIR"] = str(self._inner.state_dir)
        sem_ctx = (
            self._inner.verify_semaphore
            if self._inner.verify_semaphore is not None
            else contextlib.nullcontext()
        )
        with sem_ctx, tempfile.TemporaryDirectory(prefix="fc-verify-home-") as isolated_home:
            env = strip_host_toolchain_env(
                build_sanitized_env(
                    base_env=strip_host_toolchain_env(os.environ),
                    include_engine_python=self._inner.include_engine_python,
                    extra_env=extra_env,
                    isolated_home=isolated_home,
                )
            )
            env.update(cache_overrides)
            if self._inner.prepend_worktree_pythonpath:
                existing_pp = env.get("PYTHONPATH", "").strip()
                env["PYTHONPATH"] = (
                    f"{worktree_path}{os.pathsep}{existing_pp}"
                    if existing_pp
                    else str(worktree_path)
                )
            res = run_subprocess_bounded(
                ["/bin/sh", "-c", verify_cmd],
                cwd=worktree_path,
                env=env,
                timeout_sec=self._inner.verify_timeout_sec,
                stop_event=stop_event,
            )
            if res.timed_out:
                return CommandExecutionResult(
                    command=verify_cmd,
                    exit_code=124,
                    stdout=res.stdout,
                    stderr=f"Verification timed out after {self._inner.verify_timeout_sec}s",
                    duration_ms=res.duration_ms,
                )
            if res.cancelled:
                return CommandExecutionResult(
                    command=verify_cmd,
                    exit_code=res.returncode,
                    stdout=res.stdout,
                    stderr="Verification cancelled by stop signal",
                    duration_ms=res.duration_ms,
                )
            return CommandExecutionResult(
                command=verify_cmd,
                exit_code=res.returncode,
                stdout=res.stdout,
                stderr=res.stderr,
                duration_ms=res.duration_ms,
            )

    def safe_cleanup_worktree(
        self,
        worktree_path: Path,
        *,
        expected_root: Path,
        expected_branch: str,
        expected_head_sha: str,
        allow_dirty: bool = False,
    ) -> None:
        cleaned_branch = self._validate_branch_token(expected_branch, "expected_branch")
        cleaned_head = expected_head_sha.strip()
        if not allow_dirty:
            cleaned_head = self._validate_rev(expected_head_sha, "expected_head_sha")
        if worktree_path.is_symlink():
            raise WorkspaceError(f"Refusing to remove symlinked worktree path: {worktree_path}")
        resolved_root = expected_root.resolve(strict=True)
        resolved_wt = worktree_path.resolve(strict=True)
        if resolved_wt == self._inner.repo_root.resolve():
            raise WorkspaceError("Refusing to remove primary checkout")
        if resolved_wt.parent != resolved_root:
            raise WorkspaceError(
                f"Refusing to remove worktree {resolved_wt}: not a direct child of {resolved_root}"
            )
        expected_ref = f"refs/heads/{cleaned_branch}"
        with self._inner.repo_locks.git_admin():
            matched_branch: str | None = None
            matched = False
            for wt_entry, b_ref in self._list_worktrees(check=True):
                if wt_entry.exists() and wt_entry.resolve() == resolved_wt:
                    matched = True
                    matched_branch = b_ref
                    break
            if not matched:
                raise WorkspaceError(f"Refusing to remove unregistered worktree: {resolved_wt}")
            if matched_branch != expected_ref:
                raise WorkspaceError(
                    f"Refusing to remove worktree {resolved_wt}: expected {expected_ref!r}, "
                    f"found {matched_branch!r}"
                )
            if not allow_dirty:
                status_out = self._inner._run_git(
                    ["status", "--porcelain", "--untracked-files=all"],
                    cwd=resolved_wt,
                    check=True,
                ).stdout
                if status_out != "":
                    raise WorkspaceError(
                        f"Refusing to remove dirty worktree {resolved_wt}: "
                        "uncommitted or untracked changes present"
                    )
                actual_head = self._inner.get_head_sha(resolved_wt)
                if actual_head != cleaned_head:
                    raise WorkspaceError(
                        f"Refusing to remove worktree {resolved_wt}: "
                        f"HEAD {actual_head} != {cleaned_head}"
                    )
            rm_args = (
                ["worktree", "remove", "--force", "--", str(resolved_wt)]
                if allow_dirty
                else [
                    "-c",
                    "status.showUntrackedFiles=all",
                    "worktree",
                    "remove",
                    "--",
                    str(resolved_wt),
                ]
            )
            self._inner._run_git(rm_args, check=True)
            self._inner._run_git(["worktree", "prune"], check=True)

    def delete_local_branch(self, branch_name: str, *, force: bool = False) -> None:
        cleaned = self._validate_branch_token(branch_name, "branch_name")
        with self._inner.repo_locks.git_admin():
            self._inner._run_git(["branch", "-D" if force else "-d", cleaned], check=True)


_REQUIRED_SOLO_SANDBOX_METHODS: tuple[str, ...] = (
    "resolve_local_branch_sha",
    "create_new_worktree",
    "is_local_ancestor",
    "get_diff_name_status",
    "get_patch_between",
    "clean_untracked_worktree_artifacts",
    "check_local_ff_landing_preconditions",
    "execute_local_ff_merge",
    "safe_cleanup_worktree",
    "delete_local_branch",
    "commit_all",
    "check_path_boundaries",
    "get_diff_between",
    "get_head_sha",
    "get_tree_oid",
    "snapshot_worktree_state",
    "run_verify",
)


def _ensure_solo_sandbox(sandbox: object) -> SoloSandboxProtocol:
    """Return `sandbox` directly if it provides FEAT-052 primitives, else wrap it."""
    if isinstance(sandbox, SoloSandboxProtocol):
        return sandbox
    if all(
        callable(getattr(sandbox, method_name, None))
        for method_name in _REQUIRED_SOLO_SANDBOX_METHODS
    ):
        return cast(SoloSandboxProtocol, sandbox)
    if isinstance(sandbox, GitWorktreeSandbox):
        return cast(SoloSandboxProtocol, _CompatSoloSandboxAdapter(sandbox))
    raise SoloPreconditionError(
        f"Sandbox {type(sandbox).__name__} does not implement FEAT-052 Solo sandbox primitives."
    )


def _build_default_solo_sandbox(
    store: SoloStore,
    *,
    protected_paths: Sequence[str],
    verify_timeout_sec: int = DEFAULT_SOLO_VERIFY_TIMEOUT_SEC,
    include_engine_python: bool = False,
) -> SoloSandboxProtocol:
    raw = GitWorktreeSandbox(
        store.repo_root,
        protected_paths=list(protected_paths),
        worktrees_root=store.worktrees_dir,
        state_dir=store.state_dir,
        include_engine_python=include_engine_python,
        verify_timeout_sec=verify_timeout_sec,
    )
    return _ensure_solo_sandbox(raw)


def _is_worktree_clean(
    sandbox: SoloSandboxProtocol, worktree_path: Path, expected_head_sha: str
) -> tuple[bool, str]:
    """Verify HEAD equals `expected_head_sha` and working tree has zero uncommitted changes."""
    actual_head = sandbox.get_head_sha(worktree_path)
    if actual_head != expected_head_sha:
        return (
            False,
            f"Worktree HEAD drifted before verify: expected {expected_head_sha}, "
            f"found {actual_head}.",
        )
    # Use a pinned snapshot comparison against a clean check via `git status` when available,
    # or `get_diff` / `collect_changed_files` fallback for synthetic sandboxes.
    inner = getattr(sandbox, "_inner", sandbox)
    run_git = getattr(inner, "_run_git", None)
    if callable(run_git):
        proc = run_git(
            ["status", "--porcelain", "--untracked-files=all"],
            cwd=worktree_path,
            check=True,
        )
        if proc.stdout.strip():
            return False, "Worktree has uncommitted or untracked changes before verify."
    return True, ""


def _has_tracked_worktree_mutations(sandbox: SoloSandboxProtocol, worktree_path: Path) -> bool:
    """Return True if tracked files in `worktree_path` were mutated after verify."""
    inner = getattr(sandbox, "_inner", sandbox)
    run_git = getattr(inner, "_run_git", None)
    if callable(run_git):
        proc = run_git(
            ["status", "--porcelain", "--untracked-files=no"],
            cwd=worktree_path,
            check=True,
        )
        return bool(proc.stdout.strip())
    return False


class SoloTaskRunner:
    """Pure, zero-pollution, fail-closed L0 Solo frozen-commit quality loop runner."""

    def __init__(
        self,
        repo_path: Path | str,
        *,
        store: SoloStore | None = None,
        sandbox: WorkspaceSandbox | None = None,
        coding_runner: AgentRunner | None = None,
        review_runner: AgentRunner | None = None,
        include_engine_python: bool = False,
    ) -> None:
        self.store = store or SoloStore(repo_path)
        self.repo_root = self.store.repo_root
        self._injected_sandbox = sandbox
        self._injected_coding_runner = coding_runner
        self._injected_review_runner = review_runner
        self._include_engine_python = include_engine_python

    def _resolve_verify_settings(
        self,
        request: SoloRunRequest,
        env: DetectedSoloEnvironment,
    ) -> tuple[str | None, str, str]:
        if request.skip_verify:
            return None, "none", ""
        if request.verify_cmd is not None:
            source = request.verify_cmd_source or "cli"
            fp = compute_verify_config_fingerprint(self.repo_root, request.verify_cmd, source)
            return request.verify_cmd, source, fp
        if request.use_detected_verify:
            if env.explicit_verify_cmd:
                source = "config"
                fp = compute_verify_config_fingerprint(
                    self.repo_root, env.explicit_verify_cmd, source
                )
                return env.explicit_verify_cmd, source, fp
            if env.recommended_verify is not None:
                source = f"auto:{env.recommended_verify.source}"
                fp = compute_verify_config_fingerprint(
                    self.repo_root, env.recommended_verify.command, source
                )
                return env.recommended_verify.command, source, fp
        return None, "none", ""

    def _resolve_runner_names(
        self,
        request: SoloRunRequest,
        env: DetectedSoloEnvironment,
    ) -> tuple[str, str | None]:
        coding_name = _infer_runner_name(self._injected_coding_runner, request.coding_runner)
        if coding_name is None:
            coding_name = _normalize_runner_name(env.recommended_runner)
        if coding_name is None:
            agy_caps = env.runner_capabilities.get(RunnerKind.ANTIGRAVITY.value)
            if agy_caps is not None and agy_caps.available and agy_caps.requires_explicit_consent:
                raise SoloTrustError(
                    "No auto-safe coding runner detected; Antigravity (`agy`) requires explicit "
                    "consent (`explicit_runner_consent=True`) and explicit runner selection."
                )
            raise SoloPreconditionError(
                "No available coding runner detected; install a supported runner or specify "
                "`coding_runner` explicitly."
            )

        if request.skip_review:
            return coding_name, None

        review_name = _infer_runner_name(self._injected_review_runner, request.review_runner)
        if review_name is None:
            if coding_name == RunnerKind.MOCK.value:
                review_name = RunnerKind.MOCK.value
            elif self._injected_coding_runner is not None and request.review_runner is None:
                review_name = coding_name
            else:
                review_name = _normalize_runner_name(env.recommended_review_runner)
                if review_name is None and coding_name != RunnerKind.ORCA.value:
                    review_name = coding_name

        if review_name == RunnerKind.ORCA.value:
            raise SoloPreconditionError("Orca cannot be used as an independent review runner.")
        return coding_name, review_name

    def _get_capabilities(
        self, runner_name: str, env: DetectedSoloEnvironment
    ) -> RunnerCapabilities | None:
        if runner_name in env.runner_capabilities:
            return env.runner_capabilities[runner_name]
        if runner_name in {
            RunnerKind.CODEX.value,
            RunnerKind.ANTIGRAVITY.value,
            RunnerKind.MOCK.value,
        }:
            return probe_runner_capabilities(runner_name)
        return None

    def _enforce_trust_gate(
        self,
        *,
        request: SoloRunRequest,
        env: DetectedSoloEnvironment,
        coding_runner_name: str,
        review_runner_name: str | None,
        verify_cmd: str | None,
        verify_cmd_source: str,
        verify_config_fingerprint: str,
    ) -> None:
        # 1. Fail closed on auto-approving providers lacking explicit consent.
        for role_label, r_name, injected in (
            ("coding", coding_runner_name, self._injected_coding_runner),
            ("review", review_runner_name, self._injected_review_runner),
        ):
            if r_name is None:
                continue
            caps = self._get_capabilities(r_name, env)
            requires_consent = bool(
                r_name == RunnerKind.ANTIGRAVITY.value
                or (caps is not None and caps.requires_explicit_consent)
                or (injected is not None and getattr(injected, "requires_explicit_consent", False))
            )
            if requires_consent and not request.explicit_runner_consent:
                raise SoloTrustError(
                    f"Refusing to run auto-approving {role_label} runner {r_name!r} without "
                    "explicit user consent (`explicit_runner_consent=True`)."
                )

        expected_trust = SoloTrustRecord(
            repo_common_dir=str(self.store.repo_common_dir),
            verify_cmd_source=verify_cmd_source,
            verify_cmd=verify_cmd,
            verify_config_fingerprint=verify_config_fingerprint,
            coding_runner=coding_runner_name,
            review_runner=review_runner_name,
        )

        # 2. If caller supplied a trust_record, strictly validate every field against expected.
        if request.trust_record is not None:
            supplied = request.trust_record
            if Path(supplied.repo_common_dir).resolve() != self.store.repo_common_dir:
                raise SoloTrustError(
                    f"Trust record repo_common_dir ({supplied.repo_common_dir}) does not match "
                    f"target repository ({self.store.repo_common_dir})."
                )
            mismatches: list[str] = []
            if supplied.verify_cmd_source != expected_trust.verify_cmd_source:
                mismatches.append(
                    f"verify_cmd_source ({supplied.verify_cmd_source!r} != "
                    f"{expected_trust.verify_cmd_source!r})"
                )
            if supplied.verify_cmd != expected_trust.verify_cmd:
                mismatches.append(
                    f"verify_cmd ({supplied.verify_cmd!r} != {expected_trust.verify_cmd!r})"
                )
            if supplied.verify_config_fingerprint != expected_trust.verify_config_fingerprint:
                mismatches.append("verify_config_fingerprint mismatch (repo config changed)")
            if supplied.coding_runner != expected_trust.coding_runner:
                mismatches.append(
                    f"coding_runner ({supplied.coding_runner!r} != "
                    f"{expected_trust.coding_runner!r})"
                )
            if supplied.review_runner != expected_trust.review_runner:
                mismatches.append(
                    f"review_runner ({supplied.review_runner!r} != "
                    f"{expected_trust.review_runner!r})"
                )
            if mismatches:
                raise SoloTrustError(
                    "Supplied SoloTrustRecord does not match proposed execution settings: "
                    + "; ".join(mismatches)
                )
            return

        # 3. Repo-sourced verify_cmd (anything other than "none"/"cli") or explicit
        # `require_trust_record=True` MUST match a persisted `SoloTrustRecord` in `SoloStore`.
        is_repo_sourced_verify = bool(verify_cmd) and verify_cmd_source not in {"none", "cli"}
        if (is_repo_sourced_verify or request.require_trust_record) and not (
            self.store.matches_trust(expected_trust)
        ):
            raise SoloTrustError(
                f"Refusing to execute unapproved Solo settings "
                f"(verify_cmd={verify_cmd!r}, source={verify_cmd_source!r}, "
                f"coding_runner={coding_runner_name!r}); supply a verified SoloTrustRecord "
                "or persist approval via SoloStore.save_trust()."
            )

    def _resolve_runner_instances(
        self,
        *,
        request: SoloRunRequest,
        env: DetectedSoloEnvironment,
        coding_runner_name: str,
        review_runner_name: str | None,
    ) -> tuple[AgentRunner, AgentRunner | None]:
        coding_inst = self._injected_coding_runner
        if coding_inst is None:
            try:
                coding_kind = RunnerKind(coding_runner_name)
            except ValueError as exc:
                raise SoloPreconditionError(
                    f"Unsupported coding runner {coding_runner_name!r}."
                ) from exc
            caps = self._get_capabilities(coding_runner_name, env)
            if caps is not None and not caps.available:
                raise SoloPreconditionError(
                    f"Coding runner {coding_runner_name!r} is unavailable: "
                    f"{caps.error or 'binary not found'}"
                )
            try:
                coding_inst = build_runner(
                    coding_kind,
                    model=request.coding_model,
                    effort=request.coding_effort,
                    coding_timeout_sec=max(30, request.budgets.coding_timeout_sec),
                    review_timeout_sec=max(30, request.budgets.review_timeout_sec),
                    capabilities=caps,
                    explicit_consent=request.explicit_runner_consent,
                )
            except ConfigError as exc:
                raise SoloTrustError(str(exc)) from exc

        if request.skip_review or review_runner_name is None:
            return coding_inst, None

        review_inst = self._injected_review_runner
        if review_inst is None:
            if (
                self._injected_coding_runner is not None
                and review_runner_name == coding_runner_name
            ):
                review_inst = coding_inst
            else:
                try:
                    review_kind = RunnerKind(review_runner_name)
                except ValueError as exc:
                    raise SoloPreconditionError(
                        f"Unsupported review runner {review_runner_name!r}."
                    ) from exc
                rev_caps = self._get_capabilities(review_runner_name, env)
                if rev_caps is not None and not rev_caps.supports_readonly_review:
                    raise SoloPreconditionError(
                        f"Review runner {review_runner_name!r} does not support read-only review: "
                        f"{rev_caps.error or 'unsupported'}"
                    )
                try:
                    review_inst = build_runner(
                        review_kind,
                        model=request.review_model,
                        effort=request.review_effort,
                        coding_timeout_sec=max(30, request.budgets.coding_timeout_sec),
                        review_timeout_sec=max(30, request.budgets.review_timeout_sec),
                        capabilities=rev_caps,
                        explicit_consent=request.explicit_runner_consent,
                        allow_shell_inspection=False,
                    )
                except ConfigError as exc:
                    raise SoloTrustError(str(exc)) from exc

        return coding_inst, review_inst

    def run(
        self,
        request: SoloRunRequest,
        *,
        detected_env: DetectedSoloEnvironment | None = None,
        progress_callback: SoloProgressCallback | None = None,
        stop_event: threading.Event | None = None,
    ) -> SoloTaskRecord:
        """Execute one isolated frozen-commit L0 Solo quality loop and persist its receipt."""
        wall_start = time.monotonic()
        budgets = request.budgets

        # Step 0a: Environment detection & Git preconditions.
        env = (
            detected_env
            if detected_env is not None
            else detect_solo_environment(self.repo_root, explicit_branch=request.base_branch)
        )
        if env.precondition_error:
            raise SoloPreconditionError(env.precondition_error)
        if env.repo_root is None or env.base_branch is None or env.base_sha is None:
            raise SoloPreconditionError(
                "Incomplete Solo environment detection: "
                "missing repo_root, base_branch, or base_sha."
            )

        base_branch = env.base_branch
        base_sha = env.base_sha
        coding_runner_name, review_runner_name = self._resolve_runner_names(request, env)
        verify_cmd, verify_cmd_source, verify_fp = self._resolve_verify_settings(request, env)

        # Step 0b: Trust gating BEFORE constructing runners, worktrees, or invoking any agent/cmd.
        self._enforce_trust_gate(
            request=request,
            env=env,
            coding_runner_name=coding_runner_name,
            review_runner_name=review_runner_name,
            verify_cmd=verify_cmd,
            verify_cmd_source=verify_cmd_source,
            verify_config_fingerprint=verify_fp,
        )

        coding_runner, review_runner = self._resolve_runner_instances(
            request=request,
            env=env,
            coding_runner_name=coding_runner_name,
            review_runner_name=review_runner_name,
        )
        is_simulated = bool(
            isinstance(coding_runner, MockRunner)
            or coding_runner_name == RunnerKind.MOCK.value
            or (
                review_runner is not None
                and (
                    isinstance(review_runner, MockRunner)
                    or review_runner_name == RunnerKind.MOCK.value
                )
            )
        )

        effective_protected_paths = _merge_protected_paths(
            explicit_config_protected=env.explicit_protected_paths,
            extra_protect_paths=request.protect_paths,
        )

        sandbox = (
            _ensure_solo_sandbox(self._injected_sandbox)
            if self._injected_sandbox is not None
            else _build_default_solo_sandbox(
                self.store,
                protected_paths=effective_protected_paths,
                verify_timeout_sec=budgets.verify_timeout_sec,
                include_engine_python=self._include_engine_python,
            )
        )

        title = request.title or _default_title_from_goal(request.goal)
        goal_sha256 = compute_goal_sha256(request.goal)

        # Step 0c: Allocate task_id, acquire per-task OS flock while holding repo_lock,
        # create fresh `-b` worktree, and persist initial RUNNING receipt atomically.
        task_lock_ctx = None
        task_id = ""
        branch_name = ""
        worktree_path: Path
        task_cache_dir: Path
        record: SoloTaskRecord

        with self.store.repo_lock(mode="solo_init"):
            task_id = self.store.next_task_id()
            branch_name = validate_git_branch_name(
                f"solo/{task_id.lower()}", field_name="branch_name"
            )
            task_lock_ctx = self.store.task_lock(task_id, mode="solo_run")
            task_lock_ctx.acquire()
            try:
                worktree_path = sandbox.create_new_worktree(task_id, branch_name, base_sha)
                task_cache_dir = self.store.task_cache_dir(task_id, create=True)
                record = self.store.save_task(
                    SoloTaskRecord(
                        task_id=task_id,
                        title=title,
                        status=SoloTaskStatus.RUNNING,
                        goal_sha256=goal_sha256,
                        base_branch=base_branch,
                        base_sha=base_sha,
                        branch_name=branch_name,
                        head_sha=None,
                        worktree_path=str(worktree_path),
                        coding_runner=coding_runner_name,
                        review_runner=review_runner_name,
                        verify_cmd=verify_cmd,
                        verify_cmd_source=verify_cmd_source,
                        verify_config_fingerprint=verify_fp,
                        allowed_paths=list(request.allowed_paths),
                        protected_paths=list(effective_protected_paths),
                        authorized_protected_paths=list(request.authorized_protected_paths),
                        max_autofix_rounds=budgets.max_autofix_rounds,
                        budgets=budgets.to_receipt_dict(),
                        is_simulated=is_simulated,
                    )
                )
            except Exception:
                task_lock_ctx.release()
                raise

        # Construct strictly in-memory SpecContract (zero L1 store touch, non-empty virtual URI).
        spec = SpecContract(
            id=task_id,
            title=title,
            kind=SpecKind.FEAT,
            status=SpecStatus.ACTIVE,
            target_branch=base_branch,
            spec_review=False,
            spec_approved=True,
            allowed_paths=list(request.allowed_paths),
            authorized_protected_paths=list(request.authorized_protected_paths),
            verify_cmd=verify_cmd,
            coding_timeout_sec=max(30, min(7200, budgets.coding_timeout_sec)),
            review_timeout_sec=max(30, min(7200, budgets.review_timeout_sec)),
            coding_model=request.coding_model,
            coding_effort=request.coding_effort,
            review_model=request.review_model,
            review_effort=request.review_effort,
            slug=task_id.lower(),
            body_markdown=request.goal,
            file_path=f"solo://{task_id}",
        )

        total_deadline = wall_start + budgets.total_timeout_sec
        total_timeout_event = threading.Event()
        total_timer = threading.Timer(budgets.total_timeout_sec, total_timeout_event.set)
        total_timer.daemon = True
        total_timer.start()
        task_stop_event = combine_stop_events(stop_event, total_timeout_event)

        emitter = _ProgressEmitter(
            task_id=task_id,
            callback=progress_callback,
            start_monotonic=wall_start,
            heartbeat_interval_sec=budgets.heartbeat_interval_sec,
        )
        emitter.start()

        def _elapsed_ms() -> int:
            return max(0, int((time.monotonic() - wall_start) * 1000))

        def _remaining_total_sec() -> float:
            return max(0.0, total_deadline - time.monotonic())

        def _persist(updates: dict[str, Any]) -> SoloTaskRecord:
            nonlocal record
            merged = dict(updates)
            merged["duration_ms"] = _elapsed_ms()
            record = self.store.save_task(record.model_copy(update=merged))
            return record

        def _finish(
            status: SoloTaskStatus,
            *,
            failure_reason: str | None = None,
            extra: dict[str, Any] | None = None,
        ) -> SoloTaskRecord:
            upd: dict[str, Any] = {
                "status": status,
                "failure_reason": failure_reason,
            }
            if extra:
                upd.update(extra)
            final = _persist(upd)
            emitter.emit(
                "completed",
                failure_reason or f"Solo task {task_id} completed with status {status.value}.",
                status=status,
            )
            return final

        review_policy = request.review_policy or ReviewPolicyConfig()
        round_num = 0
        prev_head_sha: str | None = None
        frozen_ledger: list[ReviewFinding] = []
        round_blocking_counts: list[int] = []
        round_fingerprints: list[set[str]] = []
        round_prior_ledger_closed: list[bool] = []
        seen_tree_oids: dict[str, int] = {}
        last_committed_tree_oid: str | None = None
        last_verify_fp: str | None = None
        prior_findings_for_autofix: list[ReviewFinding] = []
        verify_failure_for_autofix = ""
        session_ref: str | None = None
        review_rounds = 0

        try:
            emitter.emit(
                "init",
                f"Prepared isolated worktree for {task_id} at {base_branch}@{base_sha[:12]}.",
                round_num=0,
            )

            while True:
                if stop_event is not None and stop_event.is_set():
                    return _finish(
                        SoloTaskStatus.NEEDS_ATTENTION,
                        failure_reason="Solo task cancelled by stop_event.",
                    )
                if total_timeout_event.is_set() or _remaining_total_sec() <= 0:
                    return _finish(
                        SoloTaskStatus.NEEDS_ATTENTION,
                        failure_reason=(
                            f"Solo task exceeded total wall-clock budget "
                            f"({budgets.total_timeout_sec}s)."
                        ),
                    )

                # Step 1: Coding / Auto-Fix
                before_autofix_snap: str | None = None
                if round_num > 0:
                    sandbox.clean_untracked_worktree_artifacts(worktree_path)
                    before_autofix_snap = sandbox.snapshot_worktree_state(worktree_path)

                stage_label = "autofix" if round_num > 0 else "coding"
                emitter.emit(
                    stage_label,
                    (
                        f"Running Auto-Fix round {round_num}/{budgets.max_autofix_rounds}."
                        if round_num > 0
                        else "Running initial coding stage."
                    ),
                    round_num=round_num,
                )

                effective_coding_sec = min(budgets.coding_timeout_sec, _remaining_total_sec())
                coding_stage_stop = threading.Event()
                coding_timer = threading.Timer(effective_coding_sec, coding_stage_stop.set)
                coding_timer.daemon = True
                coding_timer.start()
                coding_stop = combine_stop_events(task_stop_event, coding_stage_stop)

                coding_req = CodingRequest(
                    run_id=task_id,
                    spec=spec,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    round_num=round_num,
                    is_autofix=(round_num > 0),
                    prior_findings=list(prior_findings_for_autofix),
                    verify_failure_output=verify_failure_for_autofix,
                    session_ref=session_ref,
                    timeout_sec=max(30, min(7200, int(effective_coding_sec) or 1)),
                    model=request.coding_model,
                    effort=request.coding_effort,
                )
                try:
                    coding_res = _call_coding_with_optional_stop_event(
                        coding_runner,
                        coding_req,
                        stop_event=coding_stop,
                    )
                    if getattr(coding_res, "session_ref", None):
                        session_ref = coding_res.session_ref
                except Exception as exc:
                    reason = _classify_coding_failure_reason(
                        exc,
                        cancelled=bool(stop_event is not None and stop_event.is_set()),
                        stage_timed_out=coding_stage_stop.is_set(),
                        total_timed_out=total_timeout_event.is_set(),
                        coding_timeout_sec=budgets.coding_timeout_sec,
                        total_timeout_sec=budgets.total_timeout_sec,
                    )
                    return _finish(SoloTaskStatus.NEEDS_ATTENTION, failure_reason=reason)
                finally:
                    coding_timer.cancel()

                if stop_event is not None and stop_event.is_set():
                    return _finish(
                        SoloTaskStatus.NEEDS_ATTENTION,
                        failure_reason="Solo task cancelled by stop_event after coding.",
                    )
                if coding_stage_stop.is_set():
                    return _finish(
                        SoloTaskStatus.NEEDS_ATTENTION,
                        failure_reason=(
                            f"Coding stage exceeded timeout budget ({budgets.coding_timeout_sec}s)."
                        ),
                    )
                if total_timeout_event.is_set():
                    return _finish(
                        SoloTaskStatus.NEEDS_ATTENTION,
                        failure_reason=(
                            f"Solo task exceeded total wall-clock budget "
                            f"({budgets.total_timeout_sec}s)."
                        ),
                    )

                if (
                    round_num > 0
                    and before_autofix_snap is not None
                    and sandbox.snapshot_worktree_state(worktree_path) == before_autofix_snap
                ):
                    return _finish(
                        SoloTaskStatus.NEEDS_ATTENTION,
                        failure_reason=(
                            f"Convergence guard tripped: Auto-Fix round {round_num} made "
                            "zero worktree changes."
                        ),
                        extra={"autofix_rounds": round_num},
                    )

                # Step 2: Commit (frozen `head_sha`)
                emitter.emit(
                    "commit",
                    f"Committing frozen snapshot (round {round_num}).",
                    round_num=round_num,
                )
                commit_msg = (
                    f"solo({task_id}): {title}"
                    if round_num == 0
                    else (
                        f"fix({task_id}): address solo review and verification feedback "
                        f"(round {round_num})"
                    )
                )
                head_sha = sandbox.commit_all(worktree_path, commit_msg)

                current_tree_oid = sandbox.get_tree_oid(worktree_path, head_sha)
                if round_num == 0 and (
                    head_sha == base_sha
                    or current_tree_oid == sandbox.get_tree_oid(worktree_path, base_sha)
                ):
                    return _finish(
                        SoloTaskStatus.NO_CHANGES,
                        failure_reason=None,
                        extra={
                            "head_sha": head_sha,
                            "no_changes": True,
                            "path_guard_status": SoloGateStatus.SKIPPED,
                            "existing_test_guard_status": SoloGateStatus.SKIPPED,
                            "review_status": SoloGateStatus.SKIPPED,
                            "verify_status": SoloGateStatus.SKIPPED,
                            "changed_files": [],
                        },
                    )

                # Tree-OID anti-stagnation guard (FIX-004): catches empty/tree-equivalent
                # commits and A -> B -> A oscillation across autofix rounds.
                if round_num > 0:
                    if (
                        last_committed_tree_oid is not None
                        and current_tree_oid == last_committed_tree_oid
                    ):
                        return _finish(
                            SoloTaskStatus.NEEDS_ATTENTION,
                            failure_reason=(
                                f"Convergence guard tripped: Auto-Fix round {round_num} produced "
                                f"an empty or tree-equivalent commit (tree OID "
                                f"{current_tree_oid[:12]} unchanged)."
                            ),
                            extra={"head_sha": head_sha},
                        )
                    if current_tree_oid in seen_tree_oids:
                        prior_round = seen_tree_oids[current_tree_oid]
                        return _finish(
                            SoloTaskStatus.NEEDS_ATTENTION,
                            failure_reason=(
                                f"Convergence guard tripped: Auto-Fix round {round_num} reverted "
                                f"worktree to prior tree OID {current_tree_oid[:12]} from round "
                                f"{prior_round} (A -> B -> A oscillation)."
                            ),
                            extra={"head_sha": head_sha},
                        )
                last_committed_tree_oid = current_tree_oid
                seen_tree_oids[current_tree_oid] = round_num

                _persist(
                    {
                        "head_sha": head_sha,
                        "autofix_rounds": round_num,
                        "path_guard_status": SoloGateStatus.PENDING,
                        "existing_test_guard_status": SoloGateStatus.PENDING,
                        "review_status": SoloGateStatus.PENDING,
                        "verify_status": SoloGateStatus.PENDING,
                    }
                )

                # Step 3: PathGuard (strictly separating `--allow` and `--authorize-protected`)
                emitter.emit("path_guard", "Checking path boundaries.", round_num=round_num)
                boundary = sandbox.check_path_boundaries(worktree_path, base_sha, spec)
                if not boundary.passed:
                    return _finish(
                        SoloTaskStatus.BOUNDARY_BLOCKED,
                        failure_reason=boundary.reason or "Path boundary check failed.",
                        extra={
                            "head_sha": head_sha,
                            "changed_files": list(boundary.changed_files),
                            "path_guard_status": SoloGateStatus.BLOCKED,
                            "existing_test_guard_status": SoloGateStatus.SKIPPED,
                            "review_status": SoloGateStatus.SKIPPED,
                            "verify_status": SoloGateStatus.SKIPPED,
                        },
                    )

                changed_files = list(boundary.changed_files)
                _persist(
                    {
                        "changed_files": changed_files,
                        "path_guard_status": SoloGateStatus.PASSED,
                    }
                )

                # Step 4: Existing-Test & Verification-Control Tamper Guard (FEAT-025 aligned)
                emitter.emit(
                    "test_guard",
                    "Checking existing-test and verification-control integrity.",
                    round_num=round_num,
                )
                name_status = sandbox.get_diff_name_status(worktree_path, base_sha, head_sha)
                tamper = evaluate_existing_test_and_control_guard(
                    name_status,
                    authorized_protected_paths=spec.authorized_protected_paths,
                )
                if not tamper.passed:
                    return _finish(
                        SoloTaskStatus.TEST_TAMPER_BLOCKED,
                        failure_reason=tamper.reason,
                        extra={
                            "head_sha": head_sha,
                            "changed_files": changed_files,
                            "added_test_files": tamper.added_test_files,
                            "touched_existing_test_files": tamper.touched_existing_test_files,
                            "verification_control_files": tamper.verification_control_files,
                            "existing_test_guard_status": SoloGateStatus.BLOCKED,
                            "review_status": SoloGateStatus.SKIPPED,
                            "verify_status": SoloGateStatus.SKIPPED,
                        },
                    )

                _persist(
                    {
                        "added_test_files": tamper.added_test_files,
                        "touched_existing_test_files": tamper.touched_existing_test_files,
                        "verification_control_files": tamper.verification_control_files,
                        "existing_test_guard_status": SoloGateStatus.PASSED,
                    }
                )

                # Step 5: Independent Review on frozen `base_sha..head_sha` (0 Lessons)
                if request.skip_review or review_runner is None:
                    _persist({"review_status": SoloGateStatus.SKIPPED})
                else:
                    if stop_event is not None and stop_event.is_set():
                        return _finish(
                            SoloTaskStatus.NEEDS_ATTENTION,
                            failure_reason="Solo task cancelled by stop_event before review.",
                        )
                    if total_timeout_event.is_set() or _remaining_total_sec() <= 0:
                        return _finish(
                            SoloTaskStatus.NEEDS_ATTENTION,
                            failure_reason=(
                                f"Solo task exceeded total wall-clock budget "
                                f"({budgets.total_timeout_sec}s) before review."
                            ),
                        )

                    emitter.emit(
                        "review",
                        f"Running independent 0-Lessons review on {head_sha[:12]} "
                        f"(round {round_num}).",
                        round_num=round_num,
                    )
                    full_diff, diff_files = sandbox.get_diff_between(
                        worktree_path, base_sha, head_sha
                    )
                    effective_review_sec = min(budgets.review_timeout_sec, _remaining_total_sec())
                    review_stage_stop = threading.Event()
                    review_timer = threading.Timer(effective_review_sec, review_stage_stop.set)
                    review_timer.daemon = True
                    review_timer.start()
                    review_stop = combine_stop_events(task_stop_event, review_stage_stop)

                    orchestrator = ReviewOrchestrator(
                        sandbox=sandbox,
                        runner=review_runner,
                        policy=review_policy,
                        review_timeout_sec=max(30, min(7200, int(effective_review_sec) or 1)),
                    )
                    try:
                        rev_res = orchestrator.execute_review(
                            run_id=task_id,
                            spec=spec,
                            worktree_path=worktree_path,
                            base_sha=base_sha,
                            head_sha=head_sha,
                            round_num=round_num,
                            diff_text=full_diff,
                            changed_files=diff_files or changed_files,
                            stage="solo",
                            prev_head_sha=prev_head_sha,
                            prior_findings=frozen_ledger,
                            stop_event=review_stop,
                        )
                    except ReadOnlyReviewViolationError as exc:
                        return _finish(
                            SoloTaskStatus.NEEDS_ATTENTION,
                            failure_reason=f"Read-only review violation: {exc}",
                            extra={
                                "review_status": SoloGateStatus.FAILED,
                                "verify_status": SoloGateStatus.SKIPPED,
                            },
                        )
                    except (RunnerTimeoutError, RunnerExecutionError, Exception) as exc:
                        if stop_event is not None and stop_event.is_set():
                            diag = "Solo task cancelled by stop_event during review."
                        elif total_timeout_event.is_set():
                            diag = (
                                f"Solo task exceeded total wall-clock budget "
                                f"({budgets.total_timeout_sec}s) during review."
                            )
                        elif review_stage_stop.is_set() or isinstance(exc, RunnerTimeoutError):
                            diag = (
                                f"Independent review timed out ({budgets.review_timeout_sec}s): "
                                f"{_excerpt(str(exc), limit=300)}"
                            )
                        else:
                            diag = (
                                "Independent review failed (autofix rounds preserved): "
                                f"{_excerpt(str(exc), limit=400)}"
                            )
                        return _finish(
                            SoloTaskStatus.NEEDS_ATTENTION,
                            failure_reason=diag,
                            extra={
                                "review_status": SoloGateStatus.FAILED,
                                "verify_status": SoloGateStatus.SKIPPED,
                            },
                        )
                    finally:
                        review_timer.cancel()

                    review_rounds += 1
                    blocking = build_issue_ledger(rev_res.findings)

                    if rev_res.completion_status != ReviewCompletionStatus.COMPLETE:
                        diag = (
                            rev_res.incomplete_reason
                            or rev_res.summary
                            or f"Independent review ended {rev_res.completion_status.value}."
                        )
                        return _finish(
                            SoloTaskStatus.NEEDS_ATTENTION,
                            failure_reason=diag,
                            extra={
                                "review_rounds": review_rounds,
                                "review_status": SoloGateStatus.FAILED,
                                "verify_status": SoloGateStatus.SKIPPED,
                                "remaining_findings": blocking,
                            },
                        )

                    prior_ledger_ids = {f.id for f in frozen_ledger} | {
                        f.origin_finding_id for f in frozen_ledger if f.origin_finding_id
                    }
                    prior_ledger_fps = {normalize_finding_fingerprint(f) for f in frozen_ledger}
                    still_open_from_ledger = any(
                        (f.origin_finding_id in prior_ledger_ids if f.origin_finding_id else False)
                        or (f.id in prior_ledger_ids)
                        or (normalize_finding_fingerprint(f) in prior_ledger_fps)
                        for f in blocking
                    )
                    prior_closed = bool(frozen_ledger) and not still_open_from_ledger

                    prev_head_sha = head_sha
                    frozen_ledger = blocking
                    round_blocking_counts.append(len(blocking))
                    round_fingerprints.append({normalize_finding_fingerprint(f) for f in blocking})
                    round_prior_ledger_closed.append(prior_closed)

                    if blocking:
                        _persist(
                            {
                                "review_rounds": review_rounds,
                                "review_status": SoloGateStatus.FAILED,
                                "remaining_findings": blocking,
                            }
                        )
                        progressed, stag_reason = evaluate_convergence_progress(
                            round_blocking_counts,
                            round_fingerprints,
                            max_stagnant_rounds=review_policy.max_stagnant_rounds,
                            round_prior_ledger_closed=round_prior_ledger_closed,
                        )
                        if not progressed:
                            return _finish(
                                SoloTaskStatus.NEEDS_ATTENTION,
                                failure_reason=stag_reason,
                                extra={"verify_status": SoloGateStatus.SKIPPED},
                            )
                        if round_num >= budgets.max_autofix_rounds:
                            return _finish(
                                SoloTaskStatus.NEEDS_ATTENTION,
                                failure_reason=(
                                    f"Circuit breaker tripped: {len(blocking)} blocking review "
                                    f"finding(s) remain after {budgets.max_autofix_rounds} "
                                    "autofix round(s)."
                                ),
                                extra={"verify_status": SoloGateStatus.SKIPPED},
                            )
                        prior_findings_for_autofix = list(blocking)
                        verify_failure_for_autofix = ""
                        round_num += 1
                        continue

                    _persist(
                        {
                            "review_rounds": review_rounds,
                            "review_status": SoloGateStatus.PASSED,
                            "remaining_findings": [],
                        }
                    )

                # Step 6: Verify on frozen `head_sha` with isolated per-task cache
                # (NEVER call `commit_all()` after verify!)
                if verify_cmd is None:
                    _persist({"verify_status": SoloGateStatus.SKIPPED})
                else:
                    if stop_event is not None and stop_event.is_set():
                        return _finish(
                            SoloTaskStatus.NEEDS_ATTENTION,
                            failure_reason="Solo task cancelled by stop_event before verify.",
                        )
                    if total_timeout_event.is_set() or _remaining_total_sec() <= 0:
                        return _finish(
                            SoloTaskStatus.NEEDS_ATTENTION,
                            failure_reason=(
                                f"Solo task exceeded total wall-clock budget "
                                f"({budgets.total_timeout_sec}s) before verify."
                            ),
                        )

                    clean_ok, clean_reason = _is_worktree_clean(sandbox, worktree_path, head_sha)
                    if not clean_ok:
                        return _finish(
                            SoloTaskStatus.NEEDS_ATTENTION,
                            failure_reason=clean_reason,
                            extra={"verify_status": SoloGateStatus.FAILED},
                        )

                    if _PYTHON_VERIFY_RE.search(verify_cmd):
                        shadow_warnings = check_python_import_shadowing(
                            self.repo_root, worktree_path=worktree_path
                        )
                        for warn in shadow_warnings:
                            emitter.emit(
                                "verify", f"Python import warning: {warn}", round_num=round_num
                            )

                    emitter.emit(
                        "verify",
                        f"Executing verification command on {head_sha[:12]}: {verify_cmd}",
                        round_num=round_num,
                    )
                    effective_verify_sec = min(budgets.verify_timeout_sec, _remaining_total_sec())
                    verify_stage_stop = threading.Event()
                    verify_timer = threading.Timer(effective_verify_sec, verify_stage_stop.set)
                    verify_timer.daemon = True
                    verify_timer.start()
                    verify_stop = combine_stop_events(task_stop_event, verify_stage_stop)

                    try:
                        verify_res = _call_verify_with_optional_kwargs(
                            sandbox,
                            worktree_path,
                            verify_cmd,
                            stop_event=verify_stop,
                            cache_dir=task_cache_dir,
                        )
                    finally:
                        verify_timer.cancel()

                    if stop_event is not None and stop_event.is_set():
                        return _finish(
                            SoloTaskStatus.NEEDS_ATTENTION,
                            failure_reason="Solo task cancelled by stop_event during verification.",
                            extra={"verify_status": SoloGateStatus.FAILED},
                        )
                    if total_timeout_event.is_set():
                        return _finish(
                            SoloTaskStatus.NEEDS_ATTENTION,
                            failure_reason=(
                                f"Solo task exceeded total wall-clock budget "
                                f"({budgets.total_timeout_sec}s) during verification."
                            ),
                            extra={"verify_status": SoloGateStatus.FAILED},
                        )
                    if verify_stage_stop.is_set() or verify_res.exit_code == 124:
                        return _finish(
                            SoloTaskStatus.NEEDS_ATTENTION,
                            failure_reason=(
                                f"Verification timed out after {budgets.verify_timeout_sec}s "
                                f"({verify_cmd})."
                            ),
                            extra={"verify_status": SoloGateStatus.FAILED},
                        )

                    if not verify_res.succeeded:
                        failure_log = _format_local_verify_failure(verify_res)
                        _persist({"verify_status": SoloGateStatus.FAILED})
                        verify_fp_cur = _normalize_verify_failure_fingerprint(failure_log)
                        if (
                            last_verify_fp is not None
                            and verify_fp_cur
                            and verify_fp_cur == last_verify_fp
                        ):
                            return _finish(
                                SoloTaskStatus.NEEDS_ATTENTION,
                                failure_reason=(
                                    "Verify stagnation guard tripped: identical verification "
                                    f"failure repeated ({verify_cmd})."
                                ),
                            )
                        last_verify_fp = verify_fp_cur

                        if round_num >= budgets.max_autofix_rounds:
                            return _finish(
                                SoloTaskStatus.NEEDS_ATTENTION,
                                failure_reason=(
                                    f"Circuit breaker tripped: verification failed "
                                    f"(exit={verify_res.exit_code}) after "
                                    f"{budgets.max_autofix_rounds} autofix round(s): "
                                    f"{_excerpt(failure_log, limit=300)}"
                                ),
                            )
                        prior_findings_for_autofix = []
                        verify_failure_for_autofix = failure_log
                        round_num += 1
                        continue

                    if _has_tracked_worktree_mutations(sandbox, worktree_path):
                        return _finish(
                            SoloTaskStatus.NEEDS_ATTENTION,
                            failure_reason=(
                                "Verification mutated tracked files in the frozen worktree; "
                                "refusing to commit post-verify mutations."
                            ),
                            extra={"verify_status": SoloGateStatus.FAILED},
                        )

                    # Clean untracked verify artifacts (e.g. `.pytest_cache`) so the worktree
                    # stays clean for post-merge `safe_cleanup_worktree(..., allow_dirty=False)`,
                    # while NEVER committing after verify.
                    sandbox.clean_untracked_worktree_artifacts(worktree_path)
                    _persist({"verify_status": SoloGateStatus.PASSED})

                # Step 7: All gates satisfied -> compute terminal status
                if is_simulated:
                    return _finish(SoloTaskStatus.SIMULATED)
                if (
                    record.verify_status == SoloGateStatus.PASSED
                    and record.review_status == SoloGateStatus.PASSED
                ):
                    return _finish(SoloTaskStatus.READY)
                return _finish(SoloTaskStatus.READY_UNVERIFIED)
        finally:
            total_timer.cancel()
            emitter.stop()
            if task_lock_ctx is not None:
                task_lock_ctx.release()


class SoloLander:
    """Fail-closed zero-drift `ff-only` lander, pinned diff viewer, and safe worktree dropper."""

    def __init__(
        self,
        repo_path: Path | str,
        *,
        store: SoloStore | None = None,
        sandbox: WorkspaceSandbox | None = None,
    ) -> None:
        self.store = store or SoloStore(repo_path)
        self.repo_root = self.store.repo_root
        self._sandbox: SoloSandboxProtocol = (
            _ensure_solo_sandbox(sandbox)
            if sandbox is not None
            else _build_default_solo_sandbox(
                self.store,
                protected_paths=SOLO_DEFAULT_PROTECTED_PATHS,
            )
        )

    def _require_task(self, task_id: str) -> SoloTaskRecord:
        normalized = normalize_solo_task_id(task_id)
        task = self.store.get_task(normalized)
        if task is None:
            raise SoloLandingError(f"Solo task {normalized!r} does not exist.")
        return task

    def _local_branch_exists(self, branch_name: str) -> bool:
        try:
            self._sandbox.resolve_local_branch_sha(branch_name)
            return True
        except WorkspaceError:
            return False

    def _complete_cleanup(
        self,
        task: SoloTaskRecord,
        *,
        allow_dirty: bool,
        force_branch_delete: bool,
    ) -> None:
        wt_path = (
            Path(task.worktree_path)
            if task.worktree_path
            else self.store.task_worktree_dir(task.task_id)
        )
        expected_head = (task.head_sha or task.base_sha).strip()
        if wt_path.exists() or wt_path.is_symlink():
            self._sandbox.safe_cleanup_worktree(
                wt_path,
                expected_root=self.store.worktrees_dir,
                expected_branch=task.branch_name,
                expected_head_sha=expected_head,
                allow_dirty=allow_dirty,
            )

        if self._local_branch_exists(task.branch_name):
            self._sandbox.delete_local_branch(task.branch_name, force=force_branch_delete)

        cache_dir = self.store.task_cache_dir(task.task_id, create=False)
        _safe_remove_cache_tree(
            cache_dir,
            expected_parent=self.store.caches_dir,
            forbidden_roots=(self.repo_root, self.store.repo_common_dir),
        )

    def diff(self, task_id: str, *, stat: bool = False) -> str:
        """Return strictly read-only pinned patch (or `--stat`) for `base_sha..head_sha`."""
        task = self._require_task(task_id)
        if task.no_changes:
            return ""
        head_sha = (task.head_sha or "").strip()
        if not head_sha:
            raise SoloLandingError(
                f"Solo task {task.task_id} has no pinned head_sha to diff against {task.base_sha}."
            )
        wt_candidate = Path(task.worktree_path) if task.worktree_path else None
        diff_cwd = (
            wt_candidate if (wt_candidate is not None and wt_candidate.is_dir()) else self.repo_root
        )
        return self._sandbox.get_patch_between(diff_cwd, task.base_sha, head_sha, stat=stat)

    def merge(self, task_id: str, *, accept_unverified: bool = False) -> SoloTaskRecord:
        """Land a verified Solo task onto its exact original branch via fail-closed `ff-only`.

        Executes two-phase `MERGING -> MERGED(merged_sha, cleanup_pending=True) -> cleanup ->
        cleanup_pending=False`. Re-invoking `merge` on a `MERGED` task with `cleanup_pending=True`
        completes pending worktree/branch/cache cleanup idempotently after verifying Git ancestry.
        """
        normalized = normalize_solo_task_id(task_id)

        with self.store.repo_lock(mode="solo_merge"):
            if self.store.is_task_lock_held(normalized):
                raise SoloLandingError(
                    f"Refusing to merge active task {normalized}: worker lock is currently held."
                )

            task = self._require_task(normalized)

            # Idempotent post-merge cleanup completion for `MERGED` + `cleanup_pending=True`.
            if task.status == SoloTaskStatus.MERGED:
                if not task.cleanup_pending:
                    raise SoloLandingError(
                        f"Solo task {task.task_id} is already merged at {task.merged_sha}."
                    )
                landed_sha = (task.merged_sha or task.head_sha or "").strip()
                if not landed_sha or not self._sandbox.is_local_ancestor(
                    landed_sha, task.base_branch
                ):
                    raise SoloLandingError(
                        f"Refusing cleanup for {task.task_id}: merged commit {landed_sha!r} is "
                        f"not an ancestor of local branch {task.base_branch!r}; worktree preserved."
                    )
                with self.store.task_lock(
                    task.task_id, mode="solo_merge_cleanup", skip_if_locked=True
                ) as tlock:
                    if tlock.skipped:
                        raise SoloLandingError(
                            f"Refusing to clean up active task {task.task_id}: lock is held."
                        )
                    try:
                        self._complete_cleanup(
                            task,
                            allow_dirty=False,
                            force_branch_delete=False,
                        )
                    except Exception as exc:
                        self.store.save_task(
                            task.model_copy(
                                update={
                                    "cleanup_pending": True,
                                    "failure_reason": (
                                        f"Post-merge cleanup failed (commit {landed_sha} is "
                                        f"already merged on {task.base_branch}): {exc}"
                                    ),
                                }
                            )
                        )
                        raise SoloLandingError(
                            f"Post-merge cleanup failed for {task.task_id} "
                            f"(re-run merge to retry cleanup): {exc}"
                        ) from exc
                    return self.store.save_task(
                        task.model_copy(
                            update={
                                "cleanup_pending": False,
                                "failure_reason": None,
                            }
                        )
                    )

            # Strict status gating (zero `--force` bypass in L0 v1).
            if task.is_simulated or task.status == SoloTaskStatus.SIMULATED:
                raise SoloLandingError(
                    f"Refusing to merge {task.task_id}: "
                    "simulated MockRunner tasks are never mergeable."
                )
            if task.status == SoloTaskStatus.READY_UNVERIFIED:
                if not accept_unverified:
                    raise SoloLandingError(
                        f"Refusing to merge unverified task {task.task_id} "
                        "(status=ready_unverified); pass `accept_unverified=True` "
                        "(`--accept-unverified`) to explicitly accept."
                    )
            elif task.status != SoloTaskStatus.READY:
                raise SoloLandingError(
                    f"Refusing to merge {task.task_id}: status is {task.status.value!r} "
                    "(only 'ready' or explicitly accepted 'ready_unverified' tasks may be merged)."
                )

            head_sha = (task.head_sha or "").strip()
            if not head_sha:
                raise SoloLandingError(
                    f"Refusing to merge {task.task_id}: missing pinned head_sha."
                )
            if task.path_guard_status != SoloGateStatus.PASSED:
                raise SoloLandingError(
                    f"Refusing to merge {task.task_id}: path_guard_status is "
                    f"{task.path_guard_status.value!r}."
                )
            if task.existing_test_guard_status != SoloGateStatus.PASSED:
                raise SoloLandingError(
                    f"Refusing to merge {task.task_id}: existing_test_guard_status is "
                    f"{task.existing_test_guard_status.value!r}."
                )

            ok, reason = self._sandbox.check_local_ff_landing_preconditions(
                base_branch=task.base_branch,
                expected_base_sha=task.base_sha,
                branch_name=task.branch_name,
                expected_head_sha=head_sha,
            )
            if not ok:
                raise SoloLandingError(
                    f"Cannot ff-only land {task.task_id} onto {task.base_branch!r}: {reason} "
                    f"Worktree and branch {task.branch_name!r} were preserved intact."
                )

            original_status = task.status
            with self.store.task_lock(
                task.task_id, mode="solo_merge", skip_if_locked=True
            ) as tlock:
                if tlock.skipped:
                    raise SoloLandingError(
                        f"Refusing to merge active task {task.task_id}: worker lock is held."
                    )

                # Phase 1: Durable MERGING intent
                task = self.store.save_task(
                    task.model_copy(
                        update={
                            "status": SoloTaskStatus.MERGING,
                            "landing_intent": "ff-only",
                            "failure_reason": None,
                        }
                    )
                )

                try:
                    landed_sha = self._sandbox.execute_local_ff_merge(
                        base_branch=task.base_branch,
                        expected_base_sha=task.base_sha,
                        expected_head_sha=head_sha,
                    )
                except Exception as exc:
                    if self._sandbox.is_local_ancestor(head_sha, task.base_branch):
                        self.store.save_task(
                            task.model_copy(
                                update={
                                    "status": SoloTaskStatus.MERGED,
                                    "merged_sha": head_sha,
                                    "cleanup_pending": True,
                                    "failure_reason": (
                                        f"Merge landed on {task.base_branch} "
                                        f"but reported error: {exc}"
                                    ),
                                }
                            )
                        )
                    else:
                        self.store.save_task(
                            task.model_copy(
                                update={
                                    "status": original_status,
                                    "landing_intent": None,
                                }
                            )
                        )
                    raise SoloLandingError(
                        f"Failed to execute ff-only merge for {task.task_id}: {exc}"
                    ) from exc

                # Phase 2: Immediately solidify MERGED + cleanup_pending=True before cleanup
                task = self.store.save_task(
                    task.model_copy(
                        update={
                            "status": SoloTaskStatus.MERGED,
                            "merged_sha": landed_sha,
                            "cleanup_pending": True,
                            "failure_reason": None,
                        }
                    )
                )

                # Phase 3: Non-destructive worktree/branch/cache cleanup
                try:
                    self._complete_cleanup(
                        task,
                        allow_dirty=False,
                        force_branch_delete=False,
                    )
                except Exception as exc:
                    self.store.save_task(
                        task.model_copy(
                            update={
                                "cleanup_pending": True,
                                "failure_reason": (
                                    f"Merged at {landed_sha} on {task.base_branch}, but cleanup "
                                    f"failed (re-run merge to retry cleanup): {exc}"
                                ),
                            }
                        )
                    )
                    raise SoloLandingError(
                        f"Task {task.task_id} merged at {landed_sha}, but post-merge cleanup "
                        f"failed (re-run merge to complete cleanup safely): {exc}"
                    ) from exc

                return self.store.save_task(
                    task.model_copy(
                        update={
                            "cleanup_pending": False,
                            "failure_reason": None,
                        }
                    )
                )

    @staticmethod
    def _validate_droppable_status(task: SoloTaskRecord) -> bool:
        """Raise fail-closed if `task` is MERGED or unreconciled MERGING; return True if DROPPED."""
        if task.status == SoloTaskStatus.MERGED:
            if task.cleanup_pending:
                raise SoloLandingError(
                    f"Refusing to drop already merged task {task.task_id} ({task.merged_sha}) "
                    "with pending cleanup; re-run `merge()` to complete post-merge cleanup "
                    "idempotently."
                )
            raise SoloLandingError(
                f"Refusing to drop already merged task {task.task_id} ({task.merged_sha})."
            )
        if task.status == SoloTaskStatus.MERGING:
            raise SoloLandingError(
                f"Refusing to drop unreconciled merging task {task.task_id}; "
                "run `reconcile_tasks()` first to determine Git ancestry truth."
            )
        return task.status == SoloTaskStatus.DROPPED

    def drop(self, task_id: str, *, force: bool = False) -> SoloTaskRecord:
        """Safely discard a non-active Solo task worktree, temp branch, and cache."""
        normalized = normalize_solo_task_id(task_id)

        with self.store.repo_lock(mode="solo_drop"):
            if self.store.is_task_lock_held(normalized):
                raise SoloLandingError(
                    f"Refusing to drop active task {normalized}: per-task worker lock is held."
                )

            task = self._require_task(normalized)
            if self._validate_droppable_status(task):
                return task

            with self.store.task_lock(task.task_id, mode="solo_drop", skip_if_locked=True) as tlock:
                if tlock.skipped:
                    raise SoloLandingError(
                        f"Refusing to drop active task {task.task_id}: "
                        "per-task worker lock is held."
                    )
                task = self._require_task(normalized)
                if self._validate_droppable_status(task):
                    return task
                try:
                    self._complete_cleanup(
                        task,
                        allow_dirty=force,
                        force_branch_delete=True,
                    )
                except Exception as exc:
                    hint = (
                        ""
                        if force
                        else (" (pass `force=True` / `--force` to discard dirty worktree changes)")
                    )
                    raise SoloLandingError(f"Refusing to drop {task.task_id}: {exc}{hint}") from exc

                return self.store.save_task(
                    task.model_copy(
                        update={
                            "status": SoloTaskStatus.DROPPED,
                            "cleanup_pending": False,
                            "failure_reason": None,
                        }
                    )
                )


__all__ = [
    "DEFAULT_SOLO_CODING_TIMEOUT_SEC",
    "DEFAULT_SOLO_HEARTBEAT_INTERVAL_SEC",
    "DEFAULT_SOLO_MAX_AUTOFIX_ROUNDS",
    "DEFAULT_SOLO_REVIEW_TIMEOUT_SEC",
    "DEFAULT_SOLO_TOTAL_TIMEOUT_SEC",
    "DEFAULT_SOLO_VERIFY_TIMEOUT_SEC",
    "SOLO_DEFAULT_PROTECTED_PATHS",
    "SOLO_DEFAULT_TEST_PATHS",
    "SOLO_VERIFICATION_CONTROL_PATHS",
    "ExistingTestGuardResult",
    "SoloBudgets",
    "SoloError",
    "SoloLander",
    "SoloLandingError",
    "SoloPreconditionError",
    "SoloProgressCallback",
    "SoloProgressEvent",
    "SoloRunRequest",
    "SoloSandboxProtocol",
    "SoloTaskRunner",
    "SoloTrustError",
    "build_solo_trust_record",
    "compute_verify_config_fingerprint",
    "evaluate_existing_test_and_control_guard",
]
