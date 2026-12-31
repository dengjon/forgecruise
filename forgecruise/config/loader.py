"""Top-level project/workspace models, layered merge, env overrides, and workspace resolution."""

from __future__ import annotations

import fnmatch
import os
import re
import shutil
import socket
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    StrictInt,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from forgecruise.config.enums import (
    _GIT_ENV_STRIP_KEYS,
    _LEGACY_ENV_ANTIGRAVITY_MODEL,
    _LOCAL_ONLY_FIELDS,
    _NESTED_MAPPING_FIELDS,
    _ORCA_LOCAL_ONLY_KEYS,
    _PROJECT_ONLY_FIELDS,
    _RESEARCH_POLICY_LOCAL_ONLY_KEYS,
    _VERIFY_EXECUTOR_LOCAL_ONLY_KEYS,
    _YAML_INT,
    DEFAULT_AGENT_IDLE_TIMEOUT_SEC,
    DEFAULT_CODING_TIMEOUT_SEC,
    DEFAULT_REVIEW_TIMEOUT_SEC,
    DEFAULT_USER_WORKSPACE_FILE,
    DEFAULT_VERIFY_IDLE_TIMEOUT_SEC,
    DEFAULT_VERIFY_TIMEOUT_SEC,
    DEPRECATED_REVIEW_POLICY_KEYS,
    ENV_CODING_EFFORT,
    ENV_CODING_MODEL,
    ENV_CODING_TIMEOUT_SEC,
    ENV_CONVERGE_EFFORT,
    ENV_CONVERGE_MODEL,
    ENV_HANDOFF_MODE,
    ENV_HOST,
    ENV_HOST_ID,
    ENV_MAX_CODING_CONTINUATIONS,
    ENV_OWNER,
    ENV_PROJECT,
    ENV_REPO_PATH,
    ENV_REVIEW_EFFORT,
    ENV_REVIEW_MODEL,
    ENV_REVIEW_RUNNER,
    ENV_REVIEW_TIMEOUT_SEC,
    ENV_RUNNER,
    ENV_SANDBOX,
    ENV_SPEC_SCOPE,
    ENV_VERIFY_TIMEOUT_SEC,
    ENV_WORKER_ROLE,
    ENV_WORKSPACE,
    PROJECT_ID_PATTERN,
    ConfigError,
    HandoffMode,
    HostKind,
    MergeFreshnessPolicy,
    PathOverlapPolicy,
    PrCreationMode,
    RunnerKind,
    SandboxKind,
    SpecIdStrategy,
    SubmoduleMode,
    VerifyExecutorMode,
    WorkerRole,
    WorkspaceMode,
    _normalize_optional_effort,
    _normalize_rel_prefix,
    _read_yaml_mapping,
    _reject_orca_review_runner,
    _strip_deprecated_review_policy_keys,
    _validate_layer_constraints,
    normalize_git_url,
    validate_commit_status_context,
    validate_project_id,
    validate_spec_id_scope,
    validate_submodule_mirrors,
    validate_verify_cache_dir,
    validate_verify_env_allowlist,
    validate_verify_env_passthrough,
    validate_verify_proxy_url,
    validate_worktree_root,
)
from forgecruise.config.policies import (
    ApprovalPolicyConfig,
    BoundaryPolicyConfig,
    BranchPolicyRule,
    ControlPolicyConfig,
    CouncilPolicyConfig,
    GitHubAppConfig,
    HostAuthConfig,
    LessonPolicyConfig,
    NotificationConfig,
    OrcaConfig,
    PrReportConfig,
    ResearchPolicyConfig,
    ReviewPolicyConfig,
    VerifyProfileRule,
    WebhookSinkConfig,
    WebhookTriggerConfig,
    _validate_research_docs_subdir,
)
from forgecruise.config.verify import VerifyExecutorConfig
from forgecruise.models import (
    DispatchMode,
    MergeStrategy,
    ReasoningEffort,
    SpecContract,
    validate_git_branch_name,
)


def _clean_git_env() -> dict[str, str]:
    """Return process environment stripped of ambient `GIT_*` overrides."""
    cleaned = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_STRIP_KEYS}
    cleaned["GIT_CONFIG_GLOBAL"] = "/dev/null"
    cleaned["GIT_CONFIG_NOSYSTEM"] = "1"
    return cleaned


def _git_metadata_key(repo: Path, *, include_index: bool) -> tuple[object, ...]:
    """Invalidate Git probes on repository, linked-worktree or index changes."""

    def stamp(path: Path) -> tuple[object, ...] | None:
        try:
            st = path.stat()
        except FileNotFoundError:
            return None
        return path, st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size

    try:
        for root in (repo, *repo.parents):
            entry = root / ".git"
            entry_stamp = stamp(entry)
            if entry_stamp is None:
                continue
            # Git walks past empty .git directories to find the enclosing repository.
            if entry.is_dir():
                with os.scandir(entry) as contents:
                    if next(contents, None) is None:
                        continue
            gitdir = entry
            if entry.is_file():
                with entry.open("rb") as pointer:
                    raw = pointer.readline(65536)
                gitdir = root / os.fsdecode(raw.removeprefix(b"gitdir: ").rstrip(b"\r\n"))
            return (
                entry_stamp,
                stamp(gitdir / "commondir"),
                stamp(gitdir / "index") if include_index else None,
            )
    except (OSError, ValueError) as exc:
        raise ConfigError(f"Cannot inspect Git metadata for {repo}") from exc
    return ()


def _resolve_git_common_dir(target_repo: Path) -> Path:
    target_repo = target_repo.expanduser().resolve()
    return _probe_common_dir(target_repo, _git_metadata_key(target_repo, include_index=False))


@lru_cache(maxsize=256)
def _probe_common_dir(target_repo: Path, metadata: tuple[object, ...]) -> Path:
    """Resolve `git --git-common-dir` with hooks/fsmonitor disabled and clean `GIT_*` env."""
    git_bin = shutil.which("git")
    if git_bin and target_repo.is_dir():
        proc = subprocess.run(
            [
                git_bin,
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            cwd=target_repo,
            env=_clean_git_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return Path(proc.stdout.strip()).resolve()
    return (target_repo / ".git").resolve()


def _is_git_tracked_file(repo_dir: Path, rel_path: str) -> bool:
    repo_dir = repo_dir.expanduser().resolve()
    return _probe_tracked_file(repo_dir, rel_path, _git_metadata_key(repo_dir, include_index=True))


@lru_cache(maxsize=256)
def _probe_tracked_file(repo_dir: Path, rel_path: str, metadata: tuple[object, ...]) -> bool:
    """Return True iff `rel_path` is tracked in Git under `repo_dir` (clean env, no hooks)."""
    git_bin = shutil.which("git")
    if not git_bin or not repo_dir.is_dir():
        return False
    try:
        proc = subprocess.run(
            [
                git_bin,
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "ls-files",
                "--error-unmatch",
                "--",
                rel_path,
            ],
            cwd=repo_dir,
            env=_clean_git_env(),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ConfigError("Cannot check machine-local file tracking") from exc
    if metadata and proc.returncode not in (0, 1):
        raise ConfigError("Cannot check machine-local file tracking")
    return proc.returncode == 0


def _validate_worktree_root_overlap(
    raw_worktree_root: str,
    *,
    resolved_base: Path,
    target_repo: Path,
    specs_root: Path,
) -> None:
    """Reject symlinks, system roots, non-dirs, and overlaps across root, base, and subdirs."""
    normalized_root = validate_worktree_root(raw_worktree_root, err_cls=ConfigError)
    normalized_base = validate_worktree_root(str(resolved_base), err_cls=ConfigError)
    normalized_worktrees = validate_worktree_root(
        str(Path(normalized_base) / "worktrees"),
        key_name="worktree_root.worktrees",
        err_cls=ConfigError,
    )
    normalized_scratch = validate_worktree_root(
        str(Path(normalized_base) / "trial-merge-scratch"),
        key_name="worktree_root.trial-merge-scratch",
        err_cls=ConfigError,
    )
    root_resolved = Path(normalized_root).resolve()
    base_resolved = Path(normalized_base).resolve()
    worktrees_resolved = Path(normalized_worktrees).resolve()
    scratch_resolved = Path(normalized_scratch).resolve()
    git_common = _resolve_git_common_dir(target_repo)
    forbidden_targets = (
        (target_repo.resolve(), "target_repo"),
        (git_common, "git_common_dir"),
        (specs_root.resolve(), "specs_root"),
    )
    for candidate in (root_resolved, base_resolved, worktrees_resolved, scratch_resolved):
        for forbidden, label in forbidden_targets:
            if (
                candidate == forbidden
                or candidate.is_relative_to(forbidden)
                or forbidden.is_relative_to(candidate)
            ):
                raise ConfigError(
                    f"Invalid 'worktree_root': {candidate} overlaps or contains "
                    f"{label} ({forbidden}). Choose a dedicated directory outside "
                    "target_repo, git_common_dir, and specs_root."
                )


def _collect_local_only_violations(data: Any, *, prefix: str = "") -> list[str]:
    """Recursively collect machine-local keys/values disallowed in tracked config files."""
    violations: list[str] = []
    if not isinstance(data, Mapping):
        return violations

    for key in sorted(_LOCAL_ONLY_FIELDS.intersection(str(k) for k in data)):
        violations.append(f"{prefix}{key}")

    ve = data.get("verify_executor")
    if ve is not None:
        ve_prefix = f"{prefix}verify_executor."
        if isinstance(ve, Mapping):
            raw_mode = ve.get("mode")
            if isinstance(raw_mode, VerifyExecutorMode):
                mode_str = raw_mode.value
            elif isinstance(raw_mode, str):
                mode_str = raw_mode.strip().lower()
            else:
                mode_str = ""
            if mode_str == VerifyExecutorMode.DOCKER_EXEC.value:
                violations.append(f"{ve_prefix}mode=docker_exec")
            for nested_key in sorted(
                _VERIFY_EXECUTOR_LOCAL_ONLY_KEYS.intersection(str(k) for k in ve)
            ):
                violations.append(f"{ve_prefix}{nested_key}")
        elif isinstance(ve, VerifyExecutorConfig):
            if ve.mode == VerifyExecutorMode.DOCKER_EXEC:
                violations.append(f"{ve_prefix}mode=docker_exec")
            for nested_key in sorted(_VERIFY_EXECUTOR_LOCAL_ONLY_KEYS):
                val = getattr(ve, nested_key, None)
                if val is not None and val != []:
                    violations.append(f"{ve_prefix}{nested_key}")

    orca = data.get("orca")
    if orca is not None:
        orca_prefix = f"{prefix}orca."
        if isinstance(orca, Mapping):
            for nested_key in sorted(_ORCA_LOCAL_ONLY_KEYS.intersection(str(k) for k in orca)):
                violations.append(f"{orca_prefix}{nested_key}")
        elif isinstance(orca, OrcaConfig):
            for nested_key in sorted(_ORCA_LOCAL_ONLY_KEYS):
                val = getattr(orca, nested_key, None)
                if val is not None or nested_key in orca.model_fields_set:
                    violations.append(f"{orca_prefix}{nested_key}")

    rp = data.get("research_policy")
    if rp is not None:
        rp_prefix = f"{prefix}research_policy."
        if isinstance(rp, Mapping):
            for nested_key in sorted(
                _RESEARCH_POLICY_LOCAL_ONLY_KEYS.intersection(str(k) for k in rp)
            ):
                violations.append(f"{rp_prefix}{nested_key}")
        elif isinstance(rp, ResearchPolicyConfig):
            if rp.backend_bindings:
                violations.append(f"{rp_prefix}backend_bindings")
            if rp.experiments_docs_root is not None:
                violations.append(f"{rp_prefix}experiments_docs_root")

    defaults_block = data.get("defaults")
    if isinstance(defaults_block, Mapping):
        violations.extend(
            _collect_local_only_violations(defaults_block, prefix=f"{prefix}defaults.")
        )
    elif isinstance(defaults_block, ProjectConfig):
        dumped = defaults_block.model_dump(mode="python")
        local_subset: dict[str, Any] = {
            k: v
            for k, v in dumped.items()
            if k in _LOCAL_ONLY_FIELDS
            and (bool(v) or (k in defaults_block.model_fields_set and v is not None))
        }
        if "verify_executor" in defaults_block.model_fields_set:
            local_subset["verify_executor"] = defaults_block.verify_executor
        if "orca" in defaults_block.model_fields_set or defaults_block.orca is not None:
            local_subset["orca"] = defaults_block.orca
        if (
            "research_policy" in defaults_block.model_fields_set
            or defaults_block.research_policy.backend_bindings
            or defaults_block.research_policy.experiments_docs_root is not None
        ):
            local_subset["research_policy"] = defaults_block.research_policy
        violations.extend(_collect_local_only_violations(local_subset, prefix=f"{prefix}defaults."))

    return sorted(dict.fromkeys(violations))


def _reject_local_only_keys(data: Any, *, source: str) -> None:
    """Reject machine-local keys and nested verify_executor/orca settings from tracked configs."""
    bad = _collect_local_only_violations(data)
    if bad:
        joined = ", ".join(bad)
        raise ConfigError(
            f"Local-only configuration key(s) not allowed in {source}: {joined}. "
            "Configure machine-specific proxy/cache/env/worktree_root/submodule_mirrors/"
            "spec_id_scope/verify_executor/orca.cli_bin overrides in gitignored "
            "`.forgecruise/local.yaml` instead."
        )


def _strip_local_only_tracked_fields(payload: dict[str, Any]) -> dict[str, Any]:
    """Remove top-level and nested `verify_executor`/`orca` local-only keys before writing YAML."""
    cleaned = dict(payload)
    for key in _LOCAL_ONLY_FIELDS:
        cleaned.pop(key, None)
    ve = cleaned.get("verify_executor")
    if isinstance(ve, dict):
        if str(ve.get("mode", "")).strip().lower() == VerifyExecutorMode.DOCKER_EXEC.value:
            cleaned.pop("verify_executor", None)
        else:
            ve_copy = {k: v for k, v in ve.items() if k not in _VERIFY_EXECUTOR_LOCAL_ONLY_KEYS}
            cleaned["verify_executor"] = ve_copy
    orca = cleaned.get("orca")
    if isinstance(orca, dict):
        orca_copy = {k: v for k, v in orca.items() if k not in _ORCA_LOCAL_ONLY_KEYS}
        if orca_copy:
            cleaned["orca"] = orca_copy
        else:
            cleaned.pop("orca", None)
    rp = cleaned.get("research_policy")
    if isinstance(rp, dict):
        rp_copy = {k: v for k, v in rp.items() if k not in _RESEARCH_POLICY_LOCAL_ONLY_KEYS}
        if rp_copy:
            cleaned["research_policy"] = rp_copy
        else:
            cleaned.pop("research_policy", None)
    return cleaned


@dataclass(frozen=True)
class ResearchDocsPaths:
    """Validated external filesystem paths for append-only research experiment/ADR docs."""

    root: Path
    experiments_dir: Path
    adr_dir: Path


def _looks_like_forgecruise_source_checkout(directory: Path) -> bool:
    if not (
        (directory / "forgecruise" / "models.py").is_file()
        and (directory / "pyproject.toml").is_file()
    ):
        return False
    try:
        pyproject_text = (directory / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return False
    return bool(re.search(r'(?m)^name\s*=\s*["\']forgecruise["\']\s*$', pyproject_text))


def _is_forgecruise_tool_checkout(candidate: Path, *, tool_repo_root: Path | None) -> bool:
    resolved_cand = candidate.resolve(strict=False)
    if tool_repo_root is not None:
        resolved_tool = tool_repo_root.resolve(strict=False)
        if (
            resolved_cand == resolved_tool
            or resolved_cand.is_relative_to(resolved_tool)
            or resolved_tool.is_relative_to(resolved_cand)
        ):
            return True
    # Detect secondary clones, git worktrees, and any subdirectory inside a ForgeCruise checkout.
    return any(
        _looks_like_forgecruise_source_checkout(ancestor)
        for ancestor in (resolved_cand, *resolved_cand.parents)
    )


def _reject_ancestor_symlinks(path: Path, *, label: str) -> None:
    cur = Path(path.anchor or "/")
    for part in path.parts[1:] if path.is_absolute() else path.parts:
        cur = cur / part
        try:
            if cur.is_symlink():
                raise ConfigError(f"Refusing symlinked path component in {label}: {cur}")
        except OSError as exc:
            raise ConfigError(f"Unable to inspect path component {cur} in {label}: {exc}") from exc


def _validate_no_symlink_escape(root: Path, rel_subdir: str, *, label: str) -> Path:
    resolved_root = root.resolve(strict=False)
    current = root
    for part in Path(rel_subdir).parts:
        current = current / part
        if current.is_symlink():
            raise ConfigError(
                f"Invalid research docs {label}: symlink component rejected at {current}"
            )
    resolved_target = current.resolve(strict=False)
    if not resolved_target.is_relative_to(resolved_root):
        raise ConfigError(
            f"Invalid research docs {label}: {current} escapes docs root {resolved_root}"
        )
    return resolved_target


def resolve_research_docs_paths(
    ctx: WorkspaceContext,
    config: ProjectConfig | None = None,
    *,
    tool_repo_root: Path | None = None,
) -> ResearchDocsPaths:
    """Resolve and validate append-only `docs/experiments` and `docs/adr` destination paths.

    Defaults to the external control-plane root (`ctx.control_root`) and fails closed on:
    - absolute or traversing subdirs,
    - symlink escapes on root, ancestor components, or subdirectory components,
    - any overlap with the ForgeCruise tool repository checkout (requiring an explicit
      external machine-local `research_policy.experiments_docs_root` override whenever
      single-repo mode points at the ForgeCruise tool repo),
    - any overlap with worktrees, `.forgecruise/state/`, or managed repo clones.
    """
    effective_cfg = config if config is not None else ctx.config
    rp = effective_cfg.research_policy
    try:
        exp_subdir = _validate_research_docs_subdir(
            rp.experiments_docs_subdir, field_name="experiments_docs_subdir"
        )
        adr_subdir = _validate_research_docs_subdir(
            rp.adr_docs_subdir, field_name="adr_docs_subdir"
        )
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc

    detected_tool_root: Path | None
    if tool_repo_root is not None:
        detected_tool_root = tool_repo_root.expanduser().resolve(strict=False)
    else:
        resolved_file = Path(__file__).resolve()
        pkg_parent = (
            resolved_file.parents[2] if len(resolved_file.parents) > 2 else resolved_file.parent
        )
        detected_tool_root = (
            pkg_parent if _looks_like_forgecruise_source_checkout(pkg_parent) else None
        )

    if rp.experiments_docs_root is not None:
        raw_root = Path(rp.experiments_docs_root).expanduser()
        if not raw_root.is_absolute() or ".." in raw_root.parts:
            raise ConfigError(
                f"Invalid research_policy.experiments_docs_root: {rp.experiments_docs_root!r}"
            )
        _reject_ancestor_symlinks(raw_root, label="research_policy.experiments_docs_root")
        base_root = raw_root
    else:
        base_root = ctx.control_root
        _reject_ancestor_symlinks(base_root, label="research docs root")

    resolved_root = base_root.resolve(strict=False)
    if _is_forgecruise_tool_checkout(resolved_root, tool_repo_root=detected_tool_root):
        raise ConfigError(
            f"Research docs root {resolved_root} overlaps the ForgeCruise tool repository "
            "checkout. Host research specs/docs in an external control-plane workspace or "
            "configure an explicit external machine-local `research_policy.experiments_docs_root` "
            "in `.forgecruise/local.yaml`."
        )

    experiments_dir = _validate_no_symlink_escape(
        base_root, exp_subdir, label="experiments_docs_subdir"
    )
    adr_dir = _validate_no_symlink_escape(base_root, adr_subdir, label="adr_docs_subdir")

    if (
        experiments_dir == adr_dir
        or experiments_dir.is_relative_to(adr_dir)
        or adr_dir.is_relative_to(experiments_dir)
    ):
        raise ConfigError(
            f"Research docs directories cannot overlap: experiments_dir={experiments_dir}, "
            f"adr_dir={adr_dir}"
        )

    forbidden_roots: list[tuple[Path, str]] = [
        (ctx.state_dir.resolve(strict=False), "state_dir"),
        (state_dir_path(ctx.workspace_root).resolve(strict=False), ".forgecruise/state"),
        (state_dir_path(ctx.control_root).resolve(strict=False), ".forgecruise/state"),
        (ctx.worktrees_dir.resolve(strict=False), "worktrees_dir"),
    ]
    if detected_tool_root is not None:
        forbidden_roots.insert(0, (detected_tool_root, "ForgeCruise tool repository"))
    if effective_cfg.worktree_root:
        forbidden_roots.append(
            (Path(effective_cfg.worktree_root).expanduser().resolve(strict=False), "worktree_root")
        )
    if ctx.managed_repo_dir is not None:
        forbidden_roots.append((ctx.managed_repo_dir.resolve(strict=False), "managed_repo_dir"))

    # The base root itself must never sit inside state/worktrees/managed_repo/tool_repo.
    for forbidden, label in forbidden_roots:
        if resolved_root == forbidden or resolved_root.is_relative_to(forbidden):
            raise ConfigError(
                f"Research docs root {resolved_root} overlaps forbidden {label} ({forbidden})."
            )
        for target_dir, target_label in (
            (experiments_dir, "experiments_dir"),
            (adr_dir, "adr_dir"),
        ):
            if (
                target_dir == forbidden
                or target_dir.is_relative_to(forbidden)
                or forbidden.is_relative_to(target_dir)
            ):
                raise ConfigError(
                    f"Research {target_label} ({target_dir}) overlaps forbidden {label} "
                    f"({forbidden})."
                )
            if _is_forgecruise_tool_checkout(target_dir, tool_repo_root=detected_tool_root):
                raise ConfigError(
                    f"Research {target_label} ({target_dir}) overlaps the ForgeCruise tool "
                    "repository checkout."
                )

    return ResearchDocsPaths(
        root=resolved_root,
        experiments_dir=experiments_dir,
        adr_dir=adr_dir,
    )


class ProjectConfig(BaseModel):
    """Canonical project-level configuration (single-repo or per-project in a workspace)."""

    model_config = ConfigDict(extra="forbid")

    project_name: str = Field(default="forgecruise", min_length=1)
    repo_url: str | None = None
    repo_path: str | None = None
    default_branch: str = Field(default="main", min_length=1)
    protected_branches: list[str] = Field(default_factory=lambda: ["main", "master", "release/*"])
    branch_policies: list[BranchPolicyRule] = Field(default_factory=list)
    protected_paths: list[str] = Field(
        default_factory=lambda: ["tests/", ".github/", ".forgecruise/"]
    )
    setup_cmd: str | None = None
    default_verify_cmd: str = Field(default="pytest -q", min_length=1)
    fast_verify_cmd: str | None = None
    verify_profiles: list[VerifyProfileRule] = Field(default_factory=list)
    prepend_worktree_pythonpath: bool = Field(default=False)
    verify_env_allowlist: list[str] = Field(default_factory=list)
    verify_env_passthrough: list[str] = Field(default_factory=list)
    verify_timeout_sec: StrictInt = Field(default=DEFAULT_VERIFY_TIMEOUT_SEC, ge=30, le=86400)
    verify_idle_timeout_sec: StrictInt = Field(
        default=DEFAULT_VERIFY_IDLE_TIMEOUT_SEC, ge=0, le=86400
    )
    verify_transient_retries: StrictInt = Field(default=0, ge=0, le=3)
    verify_total_budget_sec: StrictInt | None = Field(default=None, ge=1, le=86400)
    verify_proxy_url: str | None = None
    verify_cache_dir: str | None = None
    worktree_root: str | None = None
    submodules: SubmoduleMode = Field(default=SubmoduleMode.NONE)
    submodule_mirrors: dict[str, str] = Field(default_factory=dict)
    verify_executor: VerifyExecutorConfig = Field(default_factory=VerifyExecutorConfig)
    max_concurrent_runs: int = Field(default=2, ge=1, le=32)
    max_concurrent_verify: int | None = Field(default=None, ge=1, le=32)
    max_concurrent_agent_calls: int | None = Field(default=None, ge=1, le=64)
    path_overlap_policy: PathOverlapPolicy = Field(default=PathOverlapPolicy.DEFER)
    merge_freshness_policy: MergeFreshnessPolicy = Field(
        default=MergeFreshnessPolicy.TRIAL_MERGE_VERIFY
    )
    shutdown_grace_sec: int = Field(default=60, ge=0, le=3600)
    max_autofix_rounds: int = Field(default=2, ge=0, le=10)
    auto_resolve_conflicts: bool = Field(default=True)
    max_conflict_resolve_rounds: StrictInt = Field(default=2, ge=0, le=3)
    coding_timeout_sec: int = Field(default=DEFAULT_CODING_TIMEOUT_SEC, ge=30, le=86400)
    review_timeout_sec: int = Field(default=DEFAULT_REVIEW_TIMEOUT_SEC, ge=30, le=86400)
    agent_idle_timeout_sec: StrictInt = Field(
        default=DEFAULT_AGENT_IDLE_TIMEOUT_SEC, ge=0, le=86400
    )
    max_coding_continuations: int = Field(default=2, ge=0, le=5)
    spec_dir: str = Field(default="specs", min_length=1)
    sandbox: SandboxKind = Field(default=SandboxKind.GIT)
    runner: RunnerKind = Field(default=RunnerKind.MOCK)
    review_runner: RunnerKind | None = None
    coding_model: str | None = None
    coding_effort: ReasoningEffort | None = None
    review_model: str | None = None
    review_effort: ReasoningEffort | None = None
    converge_model: str | None = None
    converge_effort: ReasoningEffort | None = None
    orca: OrcaConfig | None = None
    host: HostKind = Field(default=HostKind.LOCAL)
    _bitbucket_root: Path | None = PrivateAttr(default=None)
    github_app: GitHubAppConfig | None = None
    worker_role: WorkerRole = Field(default=WorkerRole.ALL)
    handoff_mode: HandoffMode = Field(default=HandoffMode.NONE)
    handoff_branch: str = Field(default="fc/state", min_length=1)
    pr_creation_mode: PrCreationMode = Field(default=PrCreationMode.LOCAL_BOT)
    default_dispatch_mode: DispatchMode = Field(default=DispatchMode.ANY)
    spec_id_strategy: SpecIdStrategy = Field(default=SpecIdStrategy.SEQUENTIAL)
    spec_id_scope: str | None = None
    max_dispatch_autofix_rounds: int = Field(default=2, ge=0, le=10)
    dispatch_verify_cmd: str | None = None
    converge_verify_cmd: str | None = None
    converge_runner: RunnerKind | None = None
    owner_filter: str | None = None
    host_id: str | None = None
    host_auth: HostAuthConfig | None = None
    default_merge_strategy: MergeStrategy = Field(default=MergeStrategy.SQUASH)
    default_promotion_merge_strategy: MergeStrategy = Field(default=MergeStrategy.MERGE)
    promotion_autofix: bool = Field(default=True)
    require_checks_on_unprotected: bool = Field(default=False)
    publish_commit_status: bool = Field(default=False)
    commit_status_context: str = Field(default="forgecruise/verify", min_length=1, max_length=128)
    publish_pending_commit_status: bool = Field(default=False)
    review_policy: ReviewPolicyConfig = Field(default_factory=ReviewPolicyConfig)
    pr_report: PrReportConfig = Field(default_factory=PrReportConfig)
    boundary_policy: BoundaryPolicyConfig = Field(default_factory=BoundaryPolicyConfig)
    approval_policy: ApprovalPolicyConfig = Field(default_factory=ApprovalPolicyConfig)
    control_policy: ControlPolicyConfig = Field(default_factory=ControlPolicyConfig)
    lesson_policy: LessonPolicyConfig = Field(default_factory=LessonPolicyConfig)
    research_policy: ResearchPolicyConfig = Field(default_factory=ResearchPolicyConfig)
    notifications: NotificationConfig | None = None
    webhook_trigger: WebhookTriggerConfig | None = None

    @model_validator(mode="before")
    @classmethod
    def _validate_raw_project_config(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        _validate_layer_constraints(data, source="project config")
        copied = dict(data)
        if "review_policy" in copied and copied["review_policy"] is None:
            copied.pop("review_policy")
        if "pr_report" in copied and copied["pr_report"] is None:
            copied.pop("pr_report")
        if "boundary_policy" in copied and copied["boundary_policy"] is None:
            copied.pop("boundary_policy")
        if "approval_policy" in copied and copied["approval_policy"] is None:
            copied.pop("approval_policy")
        if "control_policy" in copied and copied["control_policy"] is None:
            copied.pop("control_policy")
        if "lesson_policy" in copied and copied["lesson_policy"] is None:
            copied.pop("lesson_policy")
        if "research_policy" in copied and copied["research_policy"] is None:
            copied.pop("research_policy")
        if "verify_executor" in copied and copied["verify_executor"] is None:
            copied.pop("verify_executor")
        if "verify_env_allowlist" in copied and copied["verify_env_allowlist"] is None:
            copied.pop("verify_env_allowlist")
        if "verify_env_passthrough" in copied and copied["verify_env_passthrough"] is None:
            copied.pop("verify_env_passthrough")
        if "verify_profiles" in copied and copied["verify_profiles"] is None:
            copied.pop("verify_profiles")
        if "branch_policies" in copied and copied["branch_policies"] is None:
            copied.pop("branch_policies")
        if "submodules" in copied and copied["submodules"] is None:
            copied.pop("submodules")
        if "submodule_mirrors" in copied and copied["submodule_mirrors"] is None:
            copied.pop("submodule_mirrors")
        for effort_key in ("coding_effort", "review_effort", "converge_effort"):
            if effort_key in copied:
                copied[effort_key] = _normalize_optional_effort(copied[effort_key])
        return copied

    @field_validator("verify_profiles")
    @classmethod
    def _validate_verify_profiles_unique(
        cls, values: list[VerifyProfileRule]
    ) -> list[VerifyProfileRule]:
        seen: set[str] = set()
        for rule in values:
            if rule.name in seen:
                raise ValueError(f"Duplicate verify_profiles rule name: {rule.name!r}")
            seen.add(rule.name)
        return values

    @field_validator("verify_env_allowlist", mode="before")
    @classmethod
    def _validate_verify_env_allowlist(cls, value: Any) -> list[str]:
        return validate_verify_env_allowlist(value, err_cls=ConfigError)

    @field_validator("verify_env_passthrough", mode="before")
    @classmethod
    def _validate_verify_env_passthrough(cls, value: Any) -> list[str]:
        return validate_verify_env_passthrough(value, err_cls=ConfigError)

    @field_validator("spec_id_scope", mode="before")
    @classmethod
    def _validate_spec_id_scope(cls, value: Any) -> str | None:
        return validate_spec_id_scope(value, err_cls=ConfigError)

    def configured_credential_env_keys(self) -> tuple[str, ...]:
        """Return configured host/app/notification/webhook credential env var names."""
        keys: list[str] = []
        if self.host_auth is not None:
            for raw in (self.host_auth.token_env, self.host_auth.human_token_env):
                if raw and raw not in keys:
                    keys.append(raw)
        if (
            self.webhook_trigger is not None
            and self.webhook_trigger.secret_env
            and self.webhook_trigger.secret_env not in keys
        ):
            keys.append(self.webhook_trigger.secret_env)
        if self.notifications is not None:
            for sink in self.notifications.sinks:
                if (
                    isinstance(sink, WebhookSinkConfig)
                    and sink.secret_env
                    and sink.secret_env not in keys
                ):
                    keys.append(sink.secret_env)
        return tuple(keys)

    @model_validator(mode="after")
    def _validate_verify_env_passthrough_credentials(self) -> ProjectConfig:
        self.validate_env_passthrough_credentials(self.configured_credential_env_keys())
        return self

    def validate_env_passthrough_credentials(self, forbidden_creds: Sequence[str]) -> None:
        """Keep project and workspace credentials out of verify and research workers."""
        validate_verify_env_passthrough(
            self.verify_env_passthrough, extra_forbidden_keys=forbidden_creds
        )
        for binding in self.research_policy.backend_bindings.values():
            validate_verify_env_passthrough(
                binding.env_allowlist, extra_forbidden_keys=forbidden_creds
            )

    @field_validator("verify_proxy_url", mode="before")
    @classmethod
    def _validate_verify_proxy_url(cls, value: Any) -> str | None:
        if value is None:
            return None
        return validate_verify_proxy_url(value, key_name="verify_proxy_url", err_cls=ConfigError)

    @field_validator("verify_cache_dir", mode="before")
    @classmethod
    def _validate_verify_cache_dir(cls, value: Any) -> str | None:
        if value is None:
            return None
        return validate_verify_cache_dir(value, key_name="verify_cache_dir", err_cls=ConfigError)

    @field_validator("worktree_root", mode="before")
    @classmethod
    def _validate_worktree_root(cls, value: Any) -> str | None:
        if value is None:
            return None
        return validate_worktree_root(value, key_name="worktree_root", err_cls=ConfigError)

    @field_validator("submodule_mirrors", mode="before")
    @classmethod
    def _validate_submodule_mirrors(cls, value: Any) -> dict[str, str]:
        return validate_submodule_mirrors(value, err_cls=ConfigError)

    @field_validator(
        "verify_timeout_sec",
        "verify_idle_timeout_sec",
        "verify_transient_retries",
        "verify_total_budget_sec",
        "agent_idle_timeout_sec",
        "max_conflict_resolve_rounds",
        mode="before",
    )
    @classmethod
    def _normalize_yaml_integer(cls, value: Any) -> Any:
        # Preserve Pydantic's numeric strings and integral floats. StrictInt rejects bool.
        return _YAML_INT.validate_python(value) if isinstance(value, (str, float)) else value

    @field_validator("agent_idle_timeout_sec", "verify_idle_timeout_sec")
    @classmethod
    def _validate_idle_timeout_sec(cls, value: int, info: ValidationInfo) -> int:
        if 1 <= value <= 29:
            raise ValueError(
                f"{info.field_name} must be 0 (disabled) or between 30 and 86400 seconds"
            )
        return value

    @field_validator("review_runner")
    @classmethod
    def _validate_review_runner(cls, value: RunnerKind | None) -> RunnerKind | None:
        _reject_orca_review_runner(value, source="project config")
        return value

    @field_validator("protected_paths")
    @classmethod
    def _validate_protected_paths(cls, values: list[str]) -> list[str]:
        return [_normalize_rel_prefix(item) for item in values]

    @field_validator("spec_dir")
    @classmethod
    def _validate_spec_dir(cls, value: str) -> str:
        directory = _normalize_rel_prefix(value).rstrip("/")
        if directory in {"", "."}:
            raise ValueError("spec_dir must name a subdirectory")
        return directory

    @field_validator("handoff_branch", "default_branch")
    @classmethod
    def _validate_branch(cls, value: str) -> str:
        return validate_git_branch_name(value)

    @field_validator("commit_status_context")
    @classmethod
    def _validate_commit_status_context(cls, value: str) -> str:
        return validate_commit_status_context(value)

    @field_validator(
        "repo_url",
        "repo_path",
        "setup_cmd",
        "fast_verify_cmd",
        "coding_model",
        "review_model",
        "converge_model",
        "dispatch_verify_cmd",
        "converge_verify_cmd",
        "owner_filter",
        "host_id",
    )
    @classmethod
    def _strip_optional_str(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    def is_protected_branch(self, branch: str) -> bool:
        """Return True if `branch` matches any configured protected branch pattern."""
        return any(fnmatch.fnmatchcase(branch, pattern) for pattern in self.protected_branches)

    def match_branch_policy(self, target_branch: str | None) -> BranchPolicyRule | None:
        """Return the first `BranchPolicyRule` matching `target_branch` via `fnmatchcase`."""
        if not target_branch:
            return None
        for rule in self.branch_policies:
            if any(fnmatch.fnmatchcase(target_branch, pattern) for pattern in rule.branches):
                return rule
        return None

    def resolved_host_id(self) -> str:
        """Return explicit `host_id`, falling back to the local machine hostname."""
        return self.host_id or socket.gethostname()


def match_branch_policy(
    config: ProjectConfig, target_branch: str | None
) -> BranchPolicyRule | None:
    """Return the first `BranchPolicyRule` matching `target_branch` via `fnmatchcase`."""
    return config.match_branch_policy(target_branch)


def requires_human_approval(config: ProjectConfig, target_branch: str) -> bool:
    """Monotonic human-approval floor: protected_branches OR policy tightening / manual hold."""
    if config.is_protected_branch(target_branch):
        return True
    rule = config.match_branch_policy(target_branch)
    return bool(rule is not None and (rule.require_human_approval or not rule.auto_merge))


def resolve_merge_strategy(config: ProjectConfig, spec: SpecContract) -> MergeStrategy:
    if spec.merge_strategy is not None:
        return spec.merge_strategy
    rule = match_branch_policy(config, spec.target_branch)
    if spec.is_promotion:
        if rule is not None and rule.promotion_merge_strategy is not None:
            return rule.promotion_merge_strategy
        return config.default_promotion_merge_strategy
    if rule is not None and rule.merge_strategy is not None:
        return rule.merge_strategy
    return config.default_merge_strategy


SQUASH_FF_ONLY_ERROR = "Merge strategy squash_ff_only requires Bitbucket Server."


def _supports_squash_ff_only(config: ProjectConfig) -> bool:
    if config.host != HostKind.BITBUCKET:
        return False
    from forgecruise.hosts.bitbucket import resolve_bitbucket_flavor

    flavor = resolve_bitbucket_flavor(
        config._bitbucket_root, host_auth=config.host_auth, repo_url=config.repo_url
    )
    return flavor == "server"


def _validate_merge_strategies(config: ProjectConfig, target_repo: Path) -> None:
    """Check the effective host after workspace, local and environment overrides."""
    if config.host == HostKind.BITBUCKET:
        # Spec overrides need the same origin lookup as the adapter. Never serialize this path.
        config._bitbucket_root = target_repo
    strategies: set[MergeStrategy | None] = {
        config.default_merge_strategy,
        config.default_promotion_merge_strategy,
    }
    for rule in config.branch_policies:
        strategies.update((rule.merge_strategy, rule.promotion_merge_strategy))
    if MergeStrategy.SQUASH_FF_ONLY in strategies and not _supports_squash_ff_only(config):
        raise ConfigError(SQUASH_FF_ONLY_ERROR)


def validate_branch_policy_for_spec(config: ProjectConfig, spec: SpecContract) -> str | None:
    """Check the effective strategy, allowed kinds and promotion eligibility."""
    strategy = resolve_merge_strategy(config, spec)
    if strategy == MergeStrategy.SQUASH_FF_ONLY and not _supports_squash_ff_only(config):
        return SQUASH_FF_ONLY_ERROR
    rule = config.match_branch_policy(spec.target_branch)
    if rule is None:
        return None
    if spec.is_promotion:
        if not rule.allow_promotion:
            return (
                f"Branch policy for {spec.target_branch!r} forbids Promotion Specs "
                f"(allow_promotion: false) for {spec.id}."
            )
        return None
    if rule.allowed_kinds is not None and spec.kind not in rule.allowed_kinds:
        allowed_str = ", ".join(k.value for k in rule.allowed_kinds) or "(none)"
        return (
            f"Branch policy for {spec.target_branch!r} does not allow kind "
            f"{spec.kind.value!r} for {spec.id} (allowed_kinds: {allowed_str})."
        )
    return None


_ALL_PROJECT_FIELDS: frozenset[str] = frozenset(ProjectConfig.model_fields)
_WORKSPACE_DEFAULT_FIELDS: frozenset[str] = (
    _ALL_PROJECT_FIELDS - _PROJECT_ONLY_FIELDS - _LOCAL_ONLY_FIELDS
)
_LOCAL_OVERRIDE_ALLOWED_FIELDS: frozenset[str] = _ALL_PROJECT_FIELDS - {"project_name"}


def deep_merge_config_dicts(
    base: Mapping[str, Any],
    override: Mapping[str, Any],
    *,
    source: str = "override",
) -> dict[str, Any]:
    """Recursively overlay `override` onto `base`, supporting explicit `None` clearing.

    - Absent key in `override`: inherited value in `base` is preserved.
    - Explicit `None` in `override`: clears the inherited scalar or nested mapping to `None`.
    - Non-mapping value for a nested config section (`orca`, `host_auth`, `github_app`,
      `review_policy`): raises `ConfigError` cleanly instead of `TypeError`.
    - `host_auth` with a different `provider`: replaces the lower-layer `host_auth` dict cleanly.
    """
    _validate_layer_constraints(override, source=source)
    merged: dict[str, Any] = dict(base)
    for key, val in override.items():
        if val is None:
            merged[key] = None
            continue

        if isinstance(val, BaseModel):
            val = val.model_dump(mode="python", exclude_unset=True)

        if key == "submodule_mirrors":
            if not isinstance(val, Mapping):
                raise ConfigError(
                    f"Invalid configuration in {source}: `submodule_mirrors` must be a YAML "
                    f"mapping or null, got {type(val).__name__}."
                )
            if not val:
                merged[key] = {}
            elif isinstance(merged.get(key), Mapping):
                merged[key] = {**merged[key], **val}
            else:
                merged[key] = dict(val)
            continue

        if key in _NESTED_MAPPING_FIELDS:
            if not isinstance(val, Mapping):
                raise ConfigError(
                    f"Invalid configuration in {source}: `{key}` must be a YAML mapping "
                    f"or null, got {type(val).__name__}."
                )
            base_val = merged.get(key)
            if isinstance(base_val, BaseModel):
                base_val = (
                    base_val.model_dump(mode="python", exclude_unset=True)
                    if key == "verify_executor"
                    else base_val.model_dump(mode="python")
                )
            if isinstance(base_val, Mapping):
                if key == "host_auth":
                    over_provider = val.get("provider")
                    base_provider = base_val.get("provider")
                    if over_provider and base_provider and str(over_provider) != str(base_provider):
                        merged[key] = dict(val)
                        continue
                if key == "verify_executor":
                    over_mode = val.get("mode")
                    base_mode = base_val.get("mode")
                    if (
                        over_mode is not None
                        and base_mode is not None
                        and str(over_mode).strip().lower() != str(base_mode).strip().lower()
                    ):
                        merged[key] = dict(val)
                        continue
                if key == "research_policy":
                    base_rp = dict(base_val)
                    over_rp = dict(val)
                    has_bindings_override = "backend_bindings" in over_rp
                    over_bindings = over_rp.pop("backend_bindings", None)
                    base_bindings = base_rp.pop("backend_bindings", None)
                    merged_rp = deep_merge_config_dicts(base_rp, over_rp, source=f"{source}.{key}")
                    if not has_bindings_override:
                        if isinstance(base_bindings, Mapping):
                            merged_rp["backend_bindings"] = dict(base_bindings)
                    elif over_bindings is None or over_bindings == {}:
                        merged_rp["backend_bindings"] = {}
                    else:
                        if not isinstance(over_bindings, Mapping):
                            raise ConfigError(
                                f"Invalid configuration in {source}.research_policy: "
                                "`backend_bindings` must be a YAML mapping or null."
                            )
                        merged_bindings: dict[str, Any] = (
                            dict(base_bindings) if isinstance(base_bindings, Mapping) else {}
                        )
                        for b_key, b_val in over_bindings.items():
                            if b_val is None:
                                merged_bindings.pop(b_key, None)
                            elif isinstance(b_val, BaseModel):
                                merged_bindings[b_key] = b_val.model_dump(mode="python")
                            elif isinstance(b_val, Mapping):
                                merged_bindings[b_key] = dict(b_val)
                            else:
                                merged_bindings[b_key] = b_val
                        merged_rp["backend_bindings"] = merged_bindings
                    merged[key] = merged_rp
                    continue
                merged[key] = deep_merge_config_dicts(base_val, val, source=f"{source}.{key}")
            else:
                if key == "research_policy" and isinstance(val.get("backend_bindings"), Mapping):
                    rp_copy = dict(val)
                    rp_copy["backend_bindings"] = {
                        k: v for k, v in val["backend_bindings"].items() if v is not None
                    }
                    merged[key] = rp_copy
                else:
                    merged[key] = dict(val)
        elif isinstance(val, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = deep_merge_config_dicts(merged[key], val, source=f"{source}.{key}")
        else:
            merged[key] = val
    return merged


def _extract_workspace_defaults_dict(raw_ws: Mapping[str, Any], *, source: str) -> dict[str, Any]:
    """Extract layered default keys from raw `workspace.yaml` (flat and/or `defaults:` block)."""
    _validate_layer_constraints(raw_ws, source=source)
    defaults_block = raw_ws.get("defaults")
    base: dict[str, Any] = {}
    if defaults_block is not None:
        if isinstance(defaults_block, BaseModel):
            base = defaults_block.model_dump(mode="python", exclude_unset=True)
        elif isinstance(defaults_block, Mapping):
            _validate_layer_constraints(defaults_block, source=f"{source} (defaults)")
            base = dict(defaults_block)
        else:
            raise ConfigError(
                f"Invalid configuration in {source}: `defaults` must be a YAML mapping "
                f"or null, got {type(defaults_block).__name__}."
            )

    flat_overrides = {key: val for key, val in raw_ws.items() if key in _WORKSPACE_DEFAULT_FIELDS}
    if not flat_overrides:
        return base
    return deep_merge_config_dicts(base, flat_overrides, source=source)


class WorkspaceConfig(BaseModel):
    """Thin workspace wrapper at `.forgecruise/workspace.yaml` delegating to `ProjectConfig`."""

    model_config = ConfigDict(extra="forbid")

    projects_dir: str = Field(default="projects", min_length=1)
    min_engine_version: str | None = None
    defaults: ProjectConfig = Field(default_factory=ProjectConfig)

    def __init__(self, **data: Any) -> None:
        super().__init__(**data)

    @model_validator(mode="before")
    @classmethod
    def _fold_workspace_defaults(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        _validate_layer_constraints(data, source="workspace.yaml")
        _reject_local_only_keys(data, source="workspace.yaml")
        wrapper: dict[str, Any] = {}
        raw_defaults: dict[str, Any] = {}

        if "defaults" in data and data["defaults"] is not None:
            raw_block = data["defaults"]
            if isinstance(raw_block, ProjectConfig):
                raw_defaults = raw_block.model_dump(mode="python")
                local_only_set: dict[str, Any] = {
                    k: v
                    for k, v in raw_defaults.items()
                    if k in _LOCAL_ONLY_FIELDS
                    and (bool(v) or (k in raw_block.model_fields_set and v is not None))
                }
                if "verify_executor" in raw_block.model_fields_set:
                    local_only_set["verify_executor"] = raw_block.verify_executor
                if "orca" in raw_block.model_fields_set or raw_block.orca is not None:
                    local_only_set["orca"] = raw_block.orca
                if (
                    "research_policy" in raw_block.model_fields_set
                    or raw_block.research_policy.backend_bindings
                    or raw_block.research_policy.experiments_docs_root is not None
                ):
                    local_only_set["research_policy"] = raw_block.research_policy
                _reject_local_only_keys(local_only_set, source="workspace.yaml (defaults)")
                for k in _LOCAL_ONLY_FIELDS:
                    raw_defaults.pop(k, None)
                raw_rp = raw_defaults.get("research_policy")
                if isinstance(raw_rp, dict):
                    for k in _RESEARCH_POLICY_LOCAL_ONLY_KEYS:
                        raw_rp.pop(k, None)
            elif isinstance(raw_block, Mapping):
                _validate_layer_constraints(raw_block, source="workspace.yaml (defaults)")
                _reject_local_only_keys(raw_block, source="workspace.yaml (defaults)")
                unknown_in_defaults = sorted(set(raw_block.keys()) - _WORKSPACE_DEFAULT_FIELDS)
                if unknown_in_defaults:
                    raise ConfigError(
                        "Invalid workspace default key(s) in workspace.yaml (defaults): "
                        f"{', '.join(unknown_in_defaults)}"
                    )
                raw_defaults = dict(raw_block)
            else:
                raise ConfigError(
                    "Invalid configuration in workspace.yaml: `defaults` must be a YAML "
                    f"mapping or null, got {type(raw_block).__name__}."
                )

        flat_defaults: dict[str, Any] = {}
        for key, val in data.items():
            if key in {"projects_dir", "min_engine_version"}:
                wrapper[key] = val
            elif key == "defaults":
                continue
            elif key in _WORKSPACE_DEFAULT_FIELDS:
                flat_defaults[key] = val
            else:
                # Preserve unknown / project-only keys so extra="forbid" rejects them cleanly
                wrapper[key] = val

        if flat_defaults:
            raw_defaults = deep_merge_config_dicts(
                raw_defaults, flat_defaults, source="workspace.yaml"
            )
        if "verify_executor" in raw_defaults:
            raw_ve = raw_defaults["verify_executor"]
            if raw_ve is None:
                raw_defaults.pop("verify_executor")
            elif isinstance(raw_ve, Mapping):
                raw_defaults["verify_executor"] = VerifyExecutorConfig.model_validate(
                    raw_ve, context={"partial_verify_executor": True}
                )
        if raw_defaults:
            wrapper["defaults"] = raw_defaults
        return wrapper

    @field_validator("projects_dir")
    @classmethod
    def _validate_projects_dir(cls, value: str) -> str:
        return _normalize_rel_prefix(value).rstrip("/")

    @field_validator("min_engine_version")
    @classmethod
    def _strip_optional_version(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    def model_copy(
        self,
        *,
        update: Mapping[str, Any] | None = None,
        deep: bool = False,
    ) -> WorkspaceConfig:
        """Copy `WorkspaceConfig`, routing shared default field updates into `self.defaults`."""
        if not update:
            return super().model_copy(deep=deep)
        wrapper_updates: dict[str, Any] = {}
        default_updates: dict[str, Any] = {}
        for key, val in update.items():
            if key in {"projects_dir", "min_engine_version", "defaults"}:
                wrapper_updates[key] = val
            elif key in _WORKSPACE_DEFAULT_FIELDS:
                default_updates[key] = val
            else:
                wrapper_updates[key] = val
        if default_updates:
            base_defaults = wrapper_updates.get("defaults", self.defaults)
            if isinstance(base_defaults, ProjectConfig):
                wrapper_updates["defaults"] = base_defaults.model_copy(
                    update=default_updates, deep=deep
                )
        return super().model_copy(update=wrapper_updates, deep=deep)

    @property
    def worker_role(self) -> WorkerRole:
        return self.defaults.worker_role

    @property
    def owner_filter(self) -> str | None:
        return self.defaults.owner_filter

    def __getattr__(self, name: str) -> Any:
        if name in _WORKSPACE_DEFAULT_FIELDS:
            return getattr(self.defaults, name)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def to_flat_dict(self) -> dict[str, Any]:
        """Serialize workspace config as flat YAML-compatible dict (omitting `None` defaults)."""
        payload: dict[str, Any] = {"projects_dir": self.projects_dir}
        if self.min_engine_version is not None:
            payload["min_engine_version"] = self.min_engine_version
        dumped_defaults = _strip_local_only_tracked_fields(
            self.defaults.model_dump(mode="json", exclude_none=True)
        )
        for key, val in dumped_defaults.items():
            if key in _WORKSPACE_DEFAULT_FIELDS:
                payload[key] = val
        return payload


_OVERLAY_SUBMODELS: dict[str, type[BaseModel]] = {
    "orca": OrcaConfig,
    "review_policy": ReviewPolicyConfig,
    "pr_report": PrReportConfig,
    "boundary_policy": BoundaryPolicyConfig,
    "approval_policy": ApprovalPolicyConfig,
    "control_policy": ControlPolicyConfig,
    "lesson_policy": LessonPolicyConfig,
    "research_policy": ResearchPolicyConfig,
    "host_auth": HostAuthConfig,
    "github_app": GitHubAppConfig,
    "notifications": NotificationConfig,
    "webhook_trigger": WebhookTriggerConfig,
    "verify_executor": VerifyExecutorConfig,
}


def _validate_overlay_mapping(
    raw: Mapping[str, Any],
    *,
    allowed_keys: frozenset[str],
    source: str,
) -> dict[str, Any]:
    """Validate a raw partial override dict (preserving explicit `None` keys for clearing)."""
    _validate_layer_constraints(raw, source=source)

    unknown = sorted(set(raw.keys()) - allowed_keys)
    if unknown:
        raise ConfigError(f"Unknown configuration key(s) in {source}: {', '.join(unknown)}")

    cleaned: dict[str, Any] = {}
    probe_top: dict[str, Any] = {}

    for key, val in raw.items():
        if val is None:
            cleaned[key] = None
            continue
        if isinstance(val, BaseModel):
            val = val.model_dump(mode="python", exclude_unset=True)

        submodel = _OVERLAY_SUBMODELS.get(key)
        if submodel is None:
            cleaned[key] = val
            probe_top[key] = val
            continue

        assert isinstance(val, Mapping)
        extra_allowed = DEPRECATED_REVIEW_POLICY_KEYS if key == "review_policy" else ()
        sub_unknown = sorted(set(val.keys()) - set(submodel.model_fields) - set(extra_allowed))
        if sub_unknown:
            raise ConfigError(f"Unknown key(s) in {source} ({key}): {', '.join(sub_unknown)}")

        stored_val = (
            _strip_deprecated_review_policy_keys(dict(val), source=f"{source} (review_policy)")
            if key == "review_policy"
            else dict(val)
        )
        probe = {k: v for k, v in stored_val.items() if v is not None}
        if key == "review_policy":
            raw_council = probe.get("council")
            if isinstance(raw_council, BaseModel):
                raw_council = raw_council.model_dump(mode="python", exclude_unset=True)
            if isinstance(raw_council, Mapping):
                council_unknown = sorted(
                    set(raw_council.keys()) - set(CouncilPolicyConfig.model_fields)
                )
                if council_unknown:
                    raise ConfigError(
                        f"Unknown key(s) in {source} (review_policy.council): "
                        f"{', '.join(council_unknown)}"
                    )
                c_probe = {k: v for k, v in raw_council.items() if v is not None}
                if (
                    "seats" not in c_probe
                    and isinstance(c_probe.get("members"), list)
                    and len(c_probe["members"]) > 3
                ):
                    c_probe["seats"] = min(5, len(c_probe["members"]))
                probe["council"] = c_probe
        elif key == "research_policy":
            raw_bindings = probe.get("backend_bindings")
            if isinstance(raw_bindings, Mapping):
                probe["backend_bindings"] = {
                    b_key: b_val for b_key, b_val in raw_bindings.items() if b_val is not None
                }
        elif key == "host_auth":
            probe.setdefault("provider", "github")
        elif key == "github_app":
            probe.setdefault("app_id", 1)
            probe.setdefault("installation_id", 1)

        try:
            if key == "verify_executor":
                VerifyExecutorConfig.model_validate(
                    probe, context={"partial_verify_executor": True}
                )
            else:
                submodel.model_validate(stored_val if key == "notifications" else probe)
        except ValidationError as exc:
            raise ConfigError(f"Invalid `{key}` override in {source}: {exc}") from exc
        cleaned[key] = stored_val

    if probe_top:
        try:
            ProjectConfig.model_validate(probe_top)
        except ValidationError as exc:
            raise ConfigError(f"Invalid override value in {source}: {exc}") from exc

    return cleaned


def _coerce_optional_github_app(val: Any) -> GitHubAppConfig | None:
    if isinstance(val, GitHubAppConfig):
        return val
    if not isinstance(val, Mapping):
        return None
    try:
        return GitHubAppConfig.model_validate(val)
    except ValidationError:
        return None


def _coerce_optional_notifications(val: Any) -> NotificationConfig | None:
    if isinstance(val, NotificationConfig):
        return val
    if not isinstance(val, Mapping):
        return None
    try:
        return NotificationConfig.model_validate(val)
    except ValidationError:
        return None


def _coerce_optional_webhook_trigger(val: Any) -> WebhookTriggerConfig | None:
    if isinstance(val, WebhookTriggerConfig):
        return val
    if not isinstance(val, Mapping):
        return None
    try:
        return WebhookTriggerConfig.model_validate(val)
    except ValidationError:
        return None


def _webhook_listener_signature(cfg: WebhookTriggerConfig) -> tuple[Any, ...]:
    return (
        cfg.enabled,
        cfg.bind_host,
        cfg.bind_port,
        cfg.path,
        cfg.provider,
        cfg.secret_env,
    )


def _validate_webhook_trigger_consistency(
    validated_global: Mapping[str, Any],
    normalized_projects: Mapping[str, Mapping[str, Any]],
) -> None:
    """Enforce a single workspace/daemon-level webhook_trigger without conflicting project binds."""
    top_raw = validated_global.get("webhook_trigger")
    top_cfg: WebhookTriggerConfig | None = None
    if top_raw is not None:
        try:
            top_cfg = WebhookTriggerConfig.model_validate(top_raw)
        except ValidationError as exc:
            raise ConfigError(f"Invalid `webhook_trigger` in local.yaml: {exc}") from exc

    resolved_entries: list[tuple[str, WebhookTriggerConfig]] = []
    if top_cfg is not None:
        resolved_entries.append(("local.yaml", top_cfg))

    for pid, proj_map in sorted(normalized_projects.items()):
        if "webhook_trigger" not in proj_map:
            continue
        proj_raw = proj_map.get("webhook_trigger")
        if proj_raw is None:
            if top_cfg is not None and top_cfg.enabled:
                raise ConfigError(
                    f"Conflicting `webhook_trigger` configuration in local.yaml (projects.{pid}): "
                    "cannot override workspace-level webhook_trigger per project."
                )
            continue
        merged_raw: dict[str, Any]
        if isinstance(top_raw, Mapping):
            merged_raw = deep_merge_config_dicts(
                top_raw, proj_raw, source=f"local.yaml (projects.{pid}).webhook_trigger"
            )
        else:
            merged_raw = dict(proj_raw)
        try:
            proj_cfg = WebhookTriggerConfig.model_validate(merged_raw)
        except ValidationError as exc:
            raise ConfigError(
                f"Invalid `webhook_trigger` in local.yaml (projects.{pid}): {exc}"
            ) from exc
        resolved_entries.append((f"projects.{pid}", proj_cfg))

    if len(resolved_entries) <= 1:
        return

    first_src, first_cfg = resolved_entries[0]
    first_sig = _webhook_listener_signature(first_cfg)
    for other_src, other_cfg in resolved_entries[1:]:
        if _webhook_listener_signature(other_cfg) != first_sig:
            raise ConfigError(
                f"Conflicting `webhook_trigger` listener configuration between {first_src} "
                f"({first_cfg.bind_host}:{first_cfg.bind_port}{first_cfg.path}, "
                f"provider={first_cfg.provider}) and {other_src} "
                f"({other_cfg.bind_host}:{other_cfg.bind_port}{other_cfg.path}, "
                f"provider={other_cfg.provider}). Configure a single daemon-level "
                "`webhook_trigger` in `.forgecruise/local.yaml`."
            )


_LOCAL_OVERRIDE_COERCERS: dict[str, Callable[[Any], Any]] = {
    "max_concurrent_runs": int,
    "host": HostKind,
    "runner": RunnerKind,
    "handoff_mode": HandoffMode,
    "handoff_branch": lambda v: str(v).strip() or None,
    "worker_role": WorkerRole,
    "pr_creation_mode": PrCreationMode,
    "default_dispatch_mode": DispatchMode,
    "owner_filter": lambda v: str(v).strip() or None,
    "spec_id_scope": lambda v: validate_spec_id_scope(v, err_cls=ConfigError),
    "github_app": _coerce_optional_github_app,
    "notifications": _coerce_optional_notifications,
    "webhook_trigger": _coerce_optional_webhook_trigger,
}


class LocalOverridesConfig(BaseModel):
    """Thin validated wrapper around gitignored `.forgecruise/local.yaml` overlay dicts."""

    model_config = ConfigDict(extra="forbid")

    overrides: dict[str, Any] = Field(default_factory=dict)
    projects: dict[str, dict[str, Any]] = Field(default_factory=dict)

    def __init__(self, **data: Any) -> None:
        super().__init__(**data)

    @model_validator(mode="before")
    @classmethod
    def _parse_raw_local_overrides(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data

        raw_projects_val = data.get("projects")
        normalized_projects: dict[str, dict[str, Any]] = {}
        if raw_projects_val is not None:
            if not isinstance(raw_projects_val, Mapping):
                raise ConfigError(
                    "Invalid configuration in local.yaml: `projects` must be a YAML mapping, "
                    f"got {type(raw_projects_val).__name__}."
                )
            for raw_pid, raw_proj in raw_projects_val.items():
                norm_pid = validate_project_id(str(raw_pid))
                if norm_pid in normalized_projects:
                    raise ConfigError(
                        f"Duplicate case-insensitive project key {raw_pid!r} in local.yaml"
                    )
                if raw_proj is None:
                    normalized_projects[norm_pid] = {}
                    continue
                if not isinstance(raw_proj, Mapping):
                    raise ConfigError(
                        f"Invalid configuration in local.yaml (projects.{raw_pid}): "
                        f"expected YAML mapping, got {type(raw_proj).__name__}."
                    )
                normalized_projects[norm_pid] = _validate_overlay_mapping(
                    raw_proj,
                    allowed_keys=_LOCAL_OVERRIDE_ALLOWED_FIELDS,
                    source=f"local.yaml (projects.{raw_pid})",
                )

        if "overrides" in data and len(data) <= 2 and set(data).issubset({"overrides", "projects"}):
            raw_global = data.get("overrides") or {}
            if not isinstance(raw_global, Mapping):
                raise ConfigError("Invalid `overrides` block in local.yaml: expected mapping")
        else:
            raw_global = {k: v for k, v in data.items() if k != "projects"}

        validated_global = _validate_overlay_mapping(
            raw_global,
            allowed_keys=_LOCAL_OVERRIDE_ALLOWED_FIELDS,
            source="local.yaml",
        )
        _validate_webhook_trigger_consistency(validated_global, normalized_projects)
        return {"overrides": validated_global, "projects": normalized_projects}

    @model_validator(mode="after")
    def _validate_workspace_passthrough(self) -> LocalOverridesConfig:
        # Each verification command and research backend inherits from the same daemon environment.
        forbidden = self.configured_secret_env_keys()
        for mapping in (self.overrides, *self.projects.values()):
            validate_verify_env_passthrough(
                mapping.get("verify_env_passthrough"), extra_forbidden_keys=forbidden
            )
            rp = mapping.get("research_policy")
            if isinstance(rp, Mapping) and isinstance(rp.get("backend_bindings"), Mapping):
                for binding in rp["backend_bindings"].values():
                    if isinstance(binding, Mapping) and binding.get("env_allowlist"):
                        validate_verify_env_passthrough(
                            binding.get("env_allowlist"), extra_forbidden_keys=forbidden
                        )
        return self

    def project_override(self, project_id: str) -> dict[str, Any] | None:
        """Return raw override mapping for `project_id` (case-insensitive), or None."""
        return self.projects.get(project_id.strip().lower())

    @property
    def worker_role(self) -> WorkerRole | None:
        val = self.overrides.get("worker_role")
        return WorkerRole(val) if val is not None else None

    @property
    def owner_filter(self) -> str | None:
        val = self.overrides.get("owner_filter")
        return str(val).strip() or None if val is not None else None

    def __getattr__(self, name: str) -> Any:
        if name in _LOCAL_OVERRIDE_COERCERS:
            val = self.overrides.get(name)
            return None if val is None else _LOCAL_OVERRIDE_COERCERS[name](val)
        if name in _LOCAL_OVERRIDE_ALLOWED_FIELDS:
            return self.overrides.get(name)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def resolve_github_app(self, base: GitHubAppConfig | None = None) -> GitHubAppConfig | None:
        """Overlay `local.yaml` `github_app` onto `base`, supporting partial & null layers."""
        if "github_app" not in self.overrides:
            return base
        val = self.overrides["github_app"]
        if val is None:
            return None
        if isinstance(val, GitHubAppConfig):
            return val
        base_dict: dict[str, Any] = base.model_dump(mode="python") if base is not None else {}
        merged = deep_merge_config_dicts(base_dict, val, source="local.yaml.github_app")
        try:
            return GitHubAppConfig.model_validate(merged)
        except ValidationError as exc:
            raise ConfigError(f"Invalid effective `github_app` configuration: {exc}") from exc

    def resolve_orca(self, base: OrcaConfig | None) -> OrcaConfig | None:
        """Apply the global machine-local Orca overlay to workspace defaults."""
        if "orca" not in self.overrides:
            return base
        override = self.overrides["orca"]
        if override is None:
            return None
        merged = deep_merge_config_dicts(
            base.model_dump() if base else {}, override, source="local.yaml.orca"
        )
        try:
            return OrcaConfig.model_validate(merged)
        except ValidationError as exc:
            raise ConfigError(f"Invalid effective `orca` configuration: {exc}") from exc

    def resolve_webhook_trigger(self) -> WebhookTriggerConfig | None:
        """Resolve the single workspace/daemon-level `WebhookTriggerConfig`, if configured."""
        top_raw = self.overrides.get("webhook_trigger")
        if top_raw is not None:
            return _coerce_optional_webhook_trigger(top_raw)
        for proj_map in self.projects.values():
            proj_raw = proj_map.get("webhook_trigger")
            if proj_raw is not None:
                return _coerce_optional_webhook_trigger(proj_raw)
        return None

    def configured_secret_env_keys(self) -> tuple[str, ...]:
        """Collect all configured host, webhook and notifier credential names in `local.yaml`."""
        keys: list[str] = []

        def _collect_from_mapping(mapping: Mapping[str, Any]) -> None:
            wt = _coerce_optional_webhook_trigger(mapping.get("webhook_trigger"))
            if wt is not None and wt.secret_env and wt.secret_env not in keys:
                keys.append(wt.secret_env)
            notif = _coerce_optional_notifications(mapping.get("notifications"))
            if notif is not None:
                for sink in notif.sinks:
                    if (
                        isinstance(sink, WebhookSinkConfig)
                        and sink.secret_env
                        and sink.secret_env not in keys
                    ):
                        keys.append(sink.secret_env)
            ha = mapping.get("host_auth")
            if isinstance(ha, Mapping):
                for field in ("token_env", "human_token_env"):
                    raw = ha.get(field)
                    if isinstance(raw, str) and raw.strip() and raw.strip() not in keys:
                        keys.append(raw.strip())

        _collect_from_mapping(self.overrides)
        for proj_map in self.projects.values():
            _collect_from_mapping(proj_map)
        return tuple(keys)


class WorkspaceContext(BaseModel):
    """Fully resolved runtime paths and effective config for a single- or multi-project run."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    mode: WorkspaceMode
    workspace_root: Path
    control_root: Path
    project_id: str | None = None
    config: ProjectConfig
    workspace_config: WorkspaceConfig | None = None
    workspace_secret_env_keys: tuple[str, ...] = Field(default=(), exclude=True)
    specs_root: Path
    lessons_dir: Path
    state_dir: Path
    runtime_db: Path
    worktrees_dir: Path
    verify_scratch_root: Path | None = None
    managed_repo_dir: Path | None = None
    target_repo: Path
    is_managed_checkout: bool = False

    @property
    def resolved_verify_scratch_root(self) -> Path:
        """Return explicit `verify_scratch_root` or default `trial-merge-scratch` path."""
        if self.verify_scratch_root is not None:
            return self.verify_scratch_root
        base_dir = self.state_dir or self.worktrees_dir.parent
        return base_dir / "trial-merge-scratch"

    @property
    def cli_project_flag(self) -> str:
        """Return `' --project <id>'` in multi-project mode, or empty string in single-repo."""
        if self.mode == WorkspaceMode.MULTI_PROJECT and self.project_id:
            return f" --project {self.project_id}"
        return ""


# ----------------------------------------------------------------------
# Canonical Filesystem Path Helpers
# ----------------------------------------------------------------------


def config_file_path(repo_root: Path) -> Path:
    """Return `.forgecruise/config.yaml` under `repo_root` (single-repo mode)."""
    return repo_root / ".forgecruise" / "config.yaml"


def workspace_config_path(workspace_root: Path) -> Path:
    """Return `.forgecruise/workspace.yaml` under `workspace_root` (multi-project mode)."""
    return workspace_root / ".forgecruise" / "workspace.yaml"


def local_overrides_path(workspace_root: Path) -> Path:
    """Return gitignored `.forgecruise/local.yaml` under `workspace_root`."""
    return workspace_root / ".forgecruise" / "local.yaml"


def state_dir_path(repo_root: Path) -> Path:
    """Return gitignored runtime state directory `.forgecruise/state`."""
    return repo_root / ".forgecruise" / "state"


def runtime_db_path(repo_root: Path) -> Path:
    """Return SQLite WAL runtime database file path for single-repo mode."""
    return state_dir_path(repo_root) / "runtime.db"


def worktrees_dir_path(repo_root: Path) -> Path:
    """Return directory containing isolated per-run Git worktrees (single-repo mode)."""
    return state_dir_path(repo_root) / "worktrees"


def specs_root_path(repo_root: Path, config: ProjectConfig) -> Path:
    """Return root directory containing `active/`, `archive/`, and `lessons/`."""
    return repo_root / config.spec_dir


def project_dir_path(workspace_root: Path, workspace_cfg: WorkspaceConfig, project_id: str) -> Path:
    """Return `projects/<project_id>` directory inside a multi-project workspace."""
    clean_id = validate_project_id(project_id)
    return workspace_root / workspace_cfg.projects_dir / clean_id


def project_config_path(project_dir: Path) -> Path:
    """Return `config.yaml` inside a workspace project directory."""
    return project_dir / "config.yaml"


def project_state_dir(workspace_root: Path, project_id: str) -> Path:
    """Return gitignored runtime state directory for one project in a multi-project workspace."""
    clean_id = validate_project_id(project_id)
    return state_dir_path(workspace_root) / "projects" / clean_id


def managed_repo_path(workspace_root: Path, project_id: str) -> Path:
    """Return gitignored managed Git clone directory for one project."""
    clean_id = validate_project_id(project_id)
    return state_dir_path(workspace_root) / "repos" / clean_id


# ----------------------------------------------------------------------
# Validation, Environment Overrides, and YAML Loading / Saving
# ----------------------------------------------------------------------


def validate_orca_surface_compatibility(
    config: ProjectConfig,
    *,
    source: str = "configuration",
) -> None:
    """Reject `orca.surface == 'terminal'` whenever coding or converge uses `RunnerKind.ORCA`."""
    if config.orca is None or config.orca.surface != "terminal":
        return
    orca_stages: list[str] = []
    if config.runner == RunnerKind.ORCA:
        orca_stages.append("runner: orca")
    if config.converge_runner == RunnerKind.ORCA:
        orca_stages.append("converge_runner: orca")
    if not orca_stages:
        return
    joined = " / ".join(orca_stages)
    raise ConfigError(
        f"Invalid {source}: `{joined}` cannot be combined with `orca.surface: terminal`. "
        "OrcaAgentRunner requires `orca.surface: chat` (structured chat sessions); "
        "set `orca.surface: chat`, or use `sandbox: orca` with a headless coding runner "
        "such as `antigravity` or `codex`."
    )


def apply_env_overrides(
    config: ProjectConfig,
    env: Mapping[str, str] | None = None,
) -> ProjectConfig:
    """Apply transient per-machine environment overrides without mutating YAML on disk."""
    source = os.environ if env is None else env
    updates: dict[str, Any] = {}

    if source.get(_LEGACY_ENV_ANTIGRAVITY_MODEL, "").strip():
        raise ConfigError(
            f"Unsupported legacy environment variable `{_LEGACY_ENV_ANTIGRAVITY_MODEL}`. "
            f"Use `{ENV_CODING_MODEL}` (and optional `{ENV_CODING_EFFORT}`) instead."
        )

    raw_sandbox = source.get(ENV_SANDBOX, "").strip().lower()
    if raw_sandbox:
        try:
            updates["sandbox"] = SandboxKind(raw_sandbox)
        except ValueError as exc:
            valid = ", ".join(item.value for item in SandboxKind)
            raise ConfigError(
                f"Invalid {ENV_SANDBOX}={raw_sandbox!r}; expected one of: {valid}"
            ) from exc

    raw_runner = source.get(ENV_RUNNER, "").strip().lower()
    if raw_runner:
        try:
            updates["runner"] = RunnerKind(raw_runner)
        except ValueError as exc:
            valid = ", ".join(item.value for item in RunnerKind)
            raise ConfigError(
                f"Invalid {ENV_RUNNER}={raw_runner!r}; expected one of: {valid}"
            ) from exc

    raw_review_runner = source.get(ENV_REVIEW_RUNNER, "").strip().lower()
    if raw_review_runner:
        try:
            parsed_rr = RunnerKind(raw_review_runner)
        except ValueError as exc:
            valid = ", ".join(item.value for item in RunnerKind if item != RunnerKind.ORCA)
            raise ConfigError(
                f"Invalid {ENV_REVIEW_RUNNER}={raw_review_runner!r}; expected one of: {valid}"
            ) from exc
        _reject_orca_review_runner(parsed_rr, source=ENV_REVIEW_RUNNER)
        updates["review_runner"] = parsed_rr

    raw_host = source.get(ENV_HOST, "").strip().lower()
    if raw_host:
        try:
            updates["host"] = HostKind(raw_host)
        except ValueError as exc:
            valid = ", ".join(item.value for item in HostKind)
            raise ConfigError(f"Invalid {ENV_HOST}={raw_host!r}; expected one of: {valid}") from exc

    for env_key, field_name in (
        (ENV_CODING_MODEL, "coding_model"),
        (ENV_REVIEW_MODEL, "review_model"),
        (ENV_CONVERGE_MODEL, "converge_model"),
    ):
        raw_val = source.get(env_key, "").strip()
        if raw_val:
            updates[field_name] = raw_val

    for env_key, field_name in (
        (ENV_CODING_EFFORT, "coding_effort"),
        (ENV_REVIEW_EFFORT, "review_effort"),
        (ENV_CONVERGE_EFFORT, "converge_effort"),
    ):
        raw_effort = source.get(env_key, "").strip().lower()
        if raw_effort:
            try:
                updates[field_name] = ReasoningEffort(raw_effort)
            except ValueError as exc:
                valid = ", ".join(item.value for item in ReasoningEffort)
                raise ConfigError(
                    f"Invalid {env_key}={raw_effort!r}; expected one of: {valid}"
                ) from exc

    raw_repo_path = source.get(ENV_REPO_PATH, "").strip()
    if raw_repo_path:
        updates["repo_path"] = raw_repo_path

    raw_owner = source.get(ENV_OWNER, "").strip()
    if raw_owner:
        updates["owner_filter"] = raw_owner

    raw_spec_scope = source.get(ENV_SPEC_SCOPE, "").strip()
    if raw_spec_scope:
        updates["spec_id_scope"] = validate_spec_id_scope(
            raw_spec_scope,
            err_cls=ConfigError,
            source=ENV_SPEC_SCOPE,
        )

    raw_worker_role = source.get(ENV_WORKER_ROLE, "").strip().lower()
    if raw_worker_role:
        try:
            updates["worker_role"] = WorkerRole(raw_worker_role)
        except ValueError as exc:
            valid = ", ".join(item.value for item in WorkerRole)
            raise ConfigError(
                f"Invalid {ENV_WORKER_ROLE}={raw_worker_role!r}; expected one of: {valid}"
            ) from exc

    raw_host_id = source.get(ENV_HOST_ID, "").strip()
    if raw_host_id:
        updates["host_id"] = raw_host_id

    raw_handoff_mode = source.get(ENV_HANDOFF_MODE, "").strip().lower()
    if raw_handoff_mode:
        try:
            updates["handoff_mode"] = HandoffMode(raw_handoff_mode)
        except ValueError as exc:
            valid = ", ".join(item.value for item in HandoffMode)
            raise ConfigError(
                f"Invalid {ENV_HANDOFF_MODE}={raw_handoff_mode!r}; expected one of: {valid}"
            ) from exc

    for env_key, field_name, min_val, max_val in (
        (ENV_CODING_TIMEOUT_SEC, "coding_timeout_sec", 30, 86400),
        (ENV_REVIEW_TIMEOUT_SEC, "review_timeout_sec", 30, 86400),
        (ENV_VERIFY_TIMEOUT_SEC, "verify_timeout_sec", 30, 86400),
        (ENV_MAX_CODING_CONTINUATIONS, "max_coding_continuations", 0, 5),
    ):
        raw_int = source.get(env_key, "").strip()
        if raw_int:
            try:
                parsed_int = int(raw_int)
            except ValueError as exc:
                raise ConfigError(
                    f"Invalid {env_key}={raw_int!r}; expected an integer "
                    f"between {min_val} and {max_val}"
                ) from exc
            if not (min_val <= parsed_int <= max_val):
                raise ConfigError(
                    f"Invalid {env_key}={raw_int!r}; expected an integer "
                    f"between {min_val} and {max_val}"
                )
            updates[field_name] = parsed_int

    effective = config if not updates else config.model_copy(update=updates)
    validate_orca_surface_compatibility(effective, source="effective configuration")
    return effective


def load_config(
    repo_root: Path,
    *,
    apply_overrides: bool = True,
    env: Mapping[str, str] | None = None,
) -> ProjectConfig:
    """Load and validate `.forgecruise/config.yaml` from `repo_root` (single-repo mode)."""
    config, _ = _load_single_config(
        repo_root, None, apply_overrides, os.environ if env is None else env
    )
    return config


def _load_single_config(
    repo_root: Path, repo_override: Path | None, apply_overrides: bool, env: Mapping[str, str]
) -> tuple[ProjectConfig, Path]:
    cfg_path = config_file_path(repo_root)
    if not cfg_path.is_file():
        raise ConfigError(
            f"Configuration file not found at {cfg_path}. Run `forgecruise init` first."
        )
    merged = _read_yaml_mapping(cfg_path, required=True)
    _reject_local_only_keys(merged, source=str(cfg_path))
    if apply_overrides:
        local_cfg = load_local_overrides(repo_root)
        if local_cfg.overrides:
            merged = deep_merge_config_dicts(
                merged,
                local_cfg.overrides,
                source=str(local_overrides_path(repo_root)),
            )
    try:
        loaded = ProjectConfig.model_validate(merged)
    except ValidationError as exc:
        raise ConfigError(f"Invalid configuration in {cfg_path}: {exc}") from exc

    effective = apply_env_overrides(loaded, env=env) if apply_overrides else loaded
    target_repo = repo_override.expanduser().resolve() if repo_override else repo_root
    if not repo_override:
        env_repo = env.get(ENV_REPO_PATH, "").strip() if apply_overrides else ""
        if env_repo:
            target_repo = Path(env_repo).expanduser().resolve()
        elif effective.repo_path:
            target_repo = _resolve_path_entry(effective.repo_path, anchor=repo_root)
    _validate_merge_strategies(effective, target_repo)
    validate_orca_surface_compatibility(effective, source=str(cfg_path))
    if effective.worktree_root:
        _validate_worktree_root_overlap(
            effective.worktree_root,
            resolved_base=Path(effective.worktree_root),
            target_repo=target_repo,
            specs_root=specs_root_path(repo_root, effective),
        )
    return effective, target_repo


def save_config(repo_root: Path, config: ProjectConfig) -> Path:
    """Write `config` to `.forgecruise/config.yaml` and ensure `.forgecruise/state` exists."""
    cfg_path = config_file_path(repo_root)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    state_dir_path(repo_root).mkdir(parents=True, exist_ok=True)
    payload = _strip_local_only_tracked_fields(
        config.model_dump(mode="json", exclude_none=True, exclude=set(_LOCAL_ONLY_FIELDS))
    )
    rendered = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    cfg_path.write_text(rendered, encoding="utf-8")
    return cfg_path


def load_workspace_config(workspace_root: Path) -> WorkspaceConfig:
    """Load and validate `.forgecruise/workspace.yaml` from `workspace_root`."""
    ws_path = workspace_config_path(workspace_root)
    if not ws_path.is_file():
        raise ConfigError(
            f"Workspace configuration not found at {ws_path}. "
            "Run `forgecruise workspace init` first."
        )
    raw_data = _read_yaml_mapping(ws_path, required=True)
    _reject_local_only_keys(raw_data, source=str(ws_path))
    if isinstance(raw_data.get("defaults"), Mapping):
        _reject_local_only_keys(raw_data["defaults"], source=f"{ws_path} (defaults)")
    try:
        return WorkspaceConfig.model_validate(raw_data)
    except ValidationError as exc:
        raise ConfigError(f"Invalid workspace configuration in {ws_path}: {exc}") from exc


def save_workspace_config(workspace_root: Path, config: WorkspaceConfig) -> Path:
    """Write `config` to `.forgecruise/workspace.yaml` and ensure state/projects dirs exist."""
    ws_path = workspace_config_path(workspace_root)
    ws_path.parent.mkdir(parents=True, exist_ok=True)
    state_dir_path(workspace_root).mkdir(parents=True, exist_ok=True)
    (workspace_root / config.projects_dir).mkdir(parents=True, exist_ok=True)
    rendered = yaml.safe_dump(config.to_flat_dict(), sort_keys=False, allow_unicode=True)
    ws_path.write_text(rendered, encoding="utf-8")
    return ws_path


def load_local_overrides(workspace_root: Path) -> LocalOverridesConfig:
    """Load optional gitignored `.forgecruise/local.yaml` overrides (rejecting tracked/symlinks)."""
    local_path = local_overrides_path(workspace_root)
    if local_path.is_symlink():
        raise ConfigError(
            f"Refusing symlinked local override file {local_path}: "
            "`.forgecruise/local.yaml` must be a regular, untracked machine-local file."
        )
    if local_path.parent.is_symlink() and local_path.exists():
        raise ConfigError(
            f"Refusing local override file inside symlinked directory {local_path.parent}: "
            "`.forgecruise/local.yaml` must be a regular, untracked machine-local file."
        )
    if not local_path.is_file():
        return LocalOverridesConfig()
    if _is_git_tracked_file(workspace_root, ".forgecruise/local.yaml"):
        raise ConfigError(
            f"Refusing Git-tracked local override file {local_path}: "
            "`.forgecruise/local.yaml` must remain untracked and machine-local."
        )
    raw_data = _read_yaml_mapping(local_path, required=False)
    try:
        return LocalOverridesConfig.model_validate(raw_data)
    except ValidationError as exc:
        raise ConfigError(f"Invalid local override file in {local_path}: {exc}") from exc


def save_project_config(project_dir: Path, config: ProjectConfig) -> Path:
    """Write a project's `config.yaml` inside `project_dir` (omitting `None` & local-only keys)."""
    project_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = project_config_path(project_dir)
    payload = _strip_local_only_tracked_fields(
        config.model_dump(mode="json", exclude_none=True, exclude=set(_LOCAL_ONLY_FIELDS))
    )
    rendered = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    cfg_path.write_text(rendered, encoding="utf-8")
    return cfg_path


def list_workspace_projects(workspace_root: Path) -> list[str]:
    """Return sorted valid project IDs registered under `workspace_root / projects_dir`."""
    ws_cfg = load_workspace_config(workspace_root)
    projects_root = workspace_root / ws_cfg.projects_dir
    if not projects_root.is_dir():
        return []
    found: list[str] = []
    for entry in sorted(projects_root.iterdir(), key=lambda p: p.name):
        if (
            entry.is_dir()
            and not entry.name.startswith(".")
            and PROJECT_ID_PATTERN.match(entry.name)
            and project_config_path(entry).is_file()
        ):
            found.append(entry.name)
    return found


# ----------------------------------------------------------------------
# Workspace Discovery & Multi-Layer Resolution
# ----------------------------------------------------------------------


def find_workspace_root(start_path: Path) -> Path | None:
    """Walk `start_path` and its parents to find `.forgecruise/workspace.yaml`."""
    current = start_path.resolve()
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        if workspace_config_path(candidate).is_file():
            return candidate
    return None


def find_single_repo_root(start_path: Path) -> Path | None:
    """Walk `start_path` and its parents to find `.forgecruise/config.yaml`."""
    current = start_path.resolve()
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        if config_file_path(candidate).is_file():
            return candidate
    return None


def read_default_workspace_hint(
    *,
    env: Mapping[str, str] | None = None,
    user_file: Path | None = None,
) -> Path | None:
    """Read machine-local default workspace path from env or user config file."""
    source = os.environ if env is None else env
    raw_env = source.get(ENV_WORKSPACE, "").strip()
    if raw_env:
        return Path(raw_env).expanduser().resolve()

    hint_file = (
        user_file if user_file is not None else Path(DEFAULT_USER_WORKSPACE_FILE).expanduser()
    )
    if hint_file.is_file():
        for line in hint_file.read_text(encoding="utf-8").splitlines():
            cleaned = line.strip()
            if cleaned and not cleaned.startswith("#"):
                return Path(cleaned).expanduser().resolve()
    return None


def detect_git_origin_url(start_path: Path) -> str | None:
    """Return `origin` remote URL for the Git repo containing `start_path`, or None."""
    git_bin = shutil.which("git")
    if not git_bin:
        return None
    cwd = start_path.expanduser().resolve()
    if cwd.is_file():
        cwd = cwd.parent
    if not cwd.is_dir():
        return None
    proc = subprocess.run(
        [
            git_bin,
            "-c",
            "core.hooksPath=/dev/null",
            "config",
            "--get",
            "remote.origin.url",
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return None


def _infer_project_from_subdir(
    start_path: Path, workspace_root: Path, workspace_cfg: WorkspaceConfig
) -> str | None:
    projects_root = (workspace_root / workspace_cfg.projects_dir).resolve()
    resolved_start = start_path.resolve()
    if resolved_start.is_file():
        resolved_start = resolved_start.parent
    try:
        rel = resolved_start.relative_to(projects_root)
    except ValueError:
        return None
    if not rel.parts:
        return None
    candidate = rel.parts[0]
    if (
        PROJECT_ID_PATTERN.match(candidate)
        and project_config_path(projects_root / candidate).is_file()
    ):
        return candidate
    return None


def _match_project_by_origin(workspace_root: Path, origin_url: str) -> str | None:
    target_key = normalize_git_url(origin_url)
    if not target_key:
        return None
    ws_cfg = load_workspace_config(workspace_root)
    matches: list[str] = []
    for proj_id in list_workspace_projects(workspace_root):
        proj_dir = project_dir_path(workspace_root, ws_cfg, proj_id)
        raw = _read_yaml_mapping(project_config_path(proj_dir), required=False)
        raw_url = raw.get("repo_url")
        if isinstance(raw_url, str) and normalize_git_url(raw_url) == target_key:
            matches.append(proj_id)
    if len(matches) == 1:
        return matches[0]
    return None


def _resolve_path_entry(raw_path: str, *, anchor: Path) -> Path:
    expanded = Path(raw_path).expanduser()
    if expanded.is_absolute():
        return expanded.resolve()
    return (anchor / expanded).resolve()


def load_workspace_project_context(
    workspace_root: Path,
    project_id: str,
    *,
    repo_override: Path | None = None,
    apply_overrides: bool = True,
    env: Mapping[str, str] | None = None,
) -> WorkspaceContext:
    """Resolve merged config and runtime paths for `project_id` inside `workspace_root`."""
    ws_root = workspace_root.resolve()
    ws_path = workspace_config_path(ws_root)
    raw_ws = _read_yaml_mapping(ws_path, required=True)
    _reject_local_only_keys(raw_ws, source=str(ws_path))
    if isinstance(raw_ws.get("defaults"), Mapping):
        _reject_local_only_keys(raw_ws["defaults"], source=f"{ws_path} (defaults)")
    try:
        ws_cfg = WorkspaceConfig.model_validate(raw_ws)
    except ValidationError as exc:
        raise ConfigError(f"Invalid workspace configuration in {ws_path}: {exc}") from exc

    clean_id = validate_project_id(project_id)
    proj_dir = project_dir_path(ws_root, ws_cfg, clean_id)
    proj_cfg_file = project_config_path(proj_dir)
    if not proj_cfg_file.is_file():
        available = list_workspace_projects(ws_root)
        hint = f" Available projects: {', '.join(available)}." if available else ""
        raise ConfigError(f"Project {clean_id!r} not found at {proj_cfg_file}.{hint}")

    # Layer 1: raw workspace.yaml shared defaults
    merged: dict[str, Any] = _extract_workspace_defaults_dict(raw_ws, source=str(ws_path))
    merged["project_name"] = clean_id

    # Layer 2: per-project config.yaml
    proj_raw = _read_yaml_mapping(proj_cfg_file, required=True)
    _reject_local_only_keys(proj_raw, source=str(proj_cfg_file))
    merged = deep_merge_config_dicts(merged, proj_raw, source=str(proj_cfg_file))
    repo_path_anchor = proj_dir

    # Layer 3: optional gitignored .forgecruise/local.yaml (global -> project[case-insensitive])
    project_local_set_worktree_root = False
    if apply_overrides:
        local_cfg = load_local_overrides(ws_root)
        local_path_str = str(local_overrides_path(ws_root))
        if local_cfg.overrides:
            merged = deep_merge_config_dicts(merged, local_cfg.overrides, source=local_path_str)
            if "repo_path" in local_cfg.overrides and local_cfg.overrides["repo_path"] is not None:
                repo_path_anchor = ws_root
        proj_local = local_cfg.project_override(clean_id)
        if proj_local:
            merged = deep_merge_config_dicts(
                merged,
                proj_local,
                source=f"{local_path_str} (projects.{clean_id})",
            )
            if "repo_path" in proj_local and proj_local["repo_path"] is not None:
                repo_path_anchor = ws_root
            if "worktree_root" in proj_local and proj_local["worktree_root"] is not None:
                project_local_set_worktree_root = True

    try:
        effective = ProjectConfig.model_validate(merged)
    except ValidationError as exc:
        raise ConfigError(
            f"Invalid merged configuration for project {clean_id!r} ({proj_cfg_file}): {exc}"
        ) from exc

    # Layer 4: environment variable overrides
    source_env = os.environ if env is None else env
    env_repo_raw = source_env.get(ENV_REPO_PATH, "").strip() if apply_overrides else ""
    if apply_overrides:
        effective = apply_env_overrides(effective, env=source_env)
    validate_orca_surface_compatibility(
        effective,
        source=f"project {clean_id!r} ({proj_cfg_file})",
    )

    # Project overrides can clear host_auth without removing the workspace credentials
    # from the daemon environment.
    workspace_secrets = set(ws_cfg.defaults.configured_credential_env_keys())
    if apply_overrides:
        workspace_secrets.update(local_cfg.configured_secret_env_keys())
    workspace_secret_env_keys = tuple(sorted(workspace_secrets))
    effective.validate_env_passthrough_credentials(workspace_secret_env_keys)

    # Resolve target_repo and managed checkout mode
    m_repo_dir = managed_repo_path(ws_root, clean_id) if effective.repo_url else None
    if repo_override is not None:
        target_repo = repo_override.expanduser().resolve()
        is_managed = False
    elif env_repo_raw:
        target_repo = Path(env_repo_raw).expanduser().resolve()
        is_managed = False
    elif effective.repo_path:
        target_repo = _resolve_path_entry(effective.repo_path, anchor=repo_path_anchor)
        is_managed = False
    elif m_repo_dir is not None:
        target_repo = m_repo_dir
        is_managed = True
    else:
        raise ConfigError(
            f"Project {clean_id!r} in {proj_cfg_file} must set `repo_url` or `repo_path`."
        )

    _validate_merge_strategies(effective, target_repo)
    specs_root = specs_root_path(proj_dir, effective)
    p_state = project_state_dir(ws_root, clean_id)
    if effective.worktree_root:
        wt_base = (
            Path(effective.worktree_root)
            if project_local_set_worktree_root
            else Path(effective.worktree_root) / clean_id
        )
        _validate_worktree_root_overlap(
            effective.worktree_root,
            resolved_base=wt_base,
            target_repo=target_repo,
            specs_root=specs_root,
        )
        resolved_worktrees_dir = wt_base / "worktrees"
        resolved_verify_scratch_root = wt_base / "trial-merge-scratch"
    else:
        resolved_worktrees_dir = p_state / "worktrees"
        resolved_verify_scratch_root = p_state / "trial-merge-scratch"
    return WorkspaceContext(
        mode=WorkspaceMode.MULTI_PROJECT,
        workspace_root=ws_root,
        control_root=proj_dir,
        project_id=clean_id,
        config=effective,
        workspace_config=ws_cfg,
        workspace_secret_env_keys=workspace_secret_env_keys,
        specs_root=specs_root,
        lessons_dir=specs_root / "lessons",
        state_dir=p_state,
        runtime_db=p_state / "runtime.db",
        worktrees_dir=resolved_worktrees_dir,
        verify_scratch_root=resolved_verify_scratch_root,
        managed_repo_dir=m_repo_dir,
        target_repo=target_repo,
        is_managed_checkout=is_managed,
    )


def _build_single_repo_context(
    single_root: Path,
    *,
    repo_override: Path | None,
    apply_overrides: bool,
    source_env: Mapping[str, str],
) -> WorkspaceContext:
    cfg, target_repo = _load_single_config(single_root, repo_override, apply_overrides, source_env)
    specs_root = specs_root_path(single_root, cfg)
    s_dir = state_dir_path(single_root)
    if cfg.worktree_root:
        wt_base = Path(cfg.worktree_root)
        _validate_worktree_root_overlap(
            cfg.worktree_root,
            resolved_base=wt_base,
            target_repo=target_repo,
            specs_root=specs_root,
        )
        resolved_worktrees_dir = wt_base / "worktrees"
        resolved_verify_scratch_root = wt_base / "trial-merge-scratch"
    else:
        resolved_worktrees_dir = worktrees_dir_path(single_root)
        resolved_verify_scratch_root = s_dir / "trial-merge-scratch"
    return WorkspaceContext(
        mode=WorkspaceMode.SINGLE_REPO,
        workspace_root=single_root,
        control_root=single_root,
        project_id=None,
        config=cfg,
        workspace_config=None,
        specs_root=specs_root,
        lessons_dir=specs_root / "lessons",
        state_dir=s_dir,
        runtime_db=runtime_db_path(single_root),
        worktrees_dir=resolved_worktrees_dir,
        verify_scratch_root=resolved_verify_scratch_root,
        managed_repo_dir=None,
        target_repo=target_repo,
        is_managed_checkout=False,
    )


def resolve_workspace(
    path: Path = Path("."),
    *,
    project: str | None = None,
    repo_override: Path | None = None,
    explicit_path: bool = False,
    apply_overrides: bool = True,
    env: Mapping[str, str] | None = None,
    user_workspace_file: Path | None = None,
) -> WorkspaceContext:
    """Resolve either a multi-project workspace or a standalone single-repo context."""
    source_env = os.environ if env is None else env
    start = path.expanduser().resolve()

    # 1. Discover nearest multi-project workspace.yaml vs single-repo config.yaml
    ws_root = find_workspace_root(start)
    single_root = find_single_repo_root(start)

    # Prefer whichever root is strictly closer (deeper) to `start`; ties prefer workspace.yaml
    prefer_single = (
        single_root is not None
        and (ws_root is None or len(single_root.parts) > len(ws_root.parts))
        and not (project and project.strip() and ws_root is not None)
    )

    if prefer_single and single_root is not None:
        return _build_single_repo_context(
            single_root,
            repo_override=repo_override,
            apply_overrides=apply_overrides,
            source_env=source_env,
        )

    if ws_root is not None:
        ws_cfg = load_workspace_config(ws_root)
        selected = (
            project.strip()
            if project and project.strip()
            else _infer_project_from_subdir(start, ws_root, ws_cfg)
            or source_env.get(ENV_PROJECT, "").strip()
            or None
        )
        if not selected:
            available = list_workspace_projects(ws_root)
            avail_text = ", ".join(available) if available else "(none registered yet)"
            raise ConfigError(
                f"Multi-project workspace detected at {ws_root}, but no project was selected. "
                f"Pass `--project <name>` or set {ENV_PROJECT}. Available projects: {avail_text}."
            )
        return load_workspace_project_context(
            ws_root,
            selected,
            repo_override=repo_override,
            apply_overrides=apply_overrides,
            env=source_env,
        )

    if single_root is not None:
        return _build_single_repo_context(
            single_root,
            repo_override=repo_override,
            apply_overrides=apply_overrides,
            source_env=source_env,
        )

    # 2. Fallback to machine-local default workspace hint (ONLY when --path was NOT explicit)
    if not explicit_path:
        hint_ws = read_default_workspace_hint(env=source_env, user_file=user_workspace_file)
        if hint_ws is not None and workspace_config_path(hint_ws).is_file():
            selected = (
                project.strip()
                if project and project.strip()
                else source_env.get(ENV_PROJECT, "").strip() or None
            )
            if not selected:
                origin = detect_git_origin_url(start)
                if origin:
                    selected = _match_project_by_origin(hint_ws, origin)
            if not selected:
                available = list_workspace_projects(hint_ws)
                avail_text = ", ".join(available) if available else "(none)"
                raise ConfigError(
                    f"Using default workspace {hint_ws}, could not auto-match current repo to "
                    f"a project. Pass `--project <name>` or set {ENV_PROJECT}. "
                    f"Available projects: {avail_text}."
                )
            return load_workspace_project_context(
                hint_ws,
                selected,
                repo_override=repo_override,
                apply_overrides=apply_overrides,
                env=source_env,
            )

    raise ConfigError(
        f"No ForgeCruise configuration found at {start}. "
        f"Run `forgecruise init` (single repo), `forgecruise workspace init` (multi-project), "
        f"or set `{ENV_WORKSPACE}`."
    )
