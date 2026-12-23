"""Configuration file IO, environment overrides, and workspace resolution."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ValidationError

from forgecruise.config.models import (
    LocalOverridesConfig,
    ProjectConfig,
    WorkspaceConfig,
    WorkspaceContext,
    config_file_path,
    local_overrides_path,
    managed_repo_path,
    project_config_path,
    project_dir_path,
    project_state_dir,
    runtime_db_path,
    specs_root_path,
    state_dir_path,
    workspace_config_path,
    worktrees_dir_path,
)
from forgecruise.config.types import (
    _LOCAL_GLOBAL_OVERRIDE_FIELDS,
    _LOCAL_PROJECT_OVERRIDE_FIELDS,
    _SHARED_WORKSPACE_FIELDS,
    DEFAULT_USER_WORKSPACE_FILE,
    ENV_ANTIGRAVITY_MODEL,
    ENV_CODING_TIMEOUT_SEC,
    ENV_HANDOFF_MODE,
    ENV_HOST,
    ENV_HOST_ID,
    ENV_MAX_CODING_CONTINUATIONS,
    ENV_OWNER,
    ENV_PROJECT,
    ENV_REPO_PATH,
    ENV_REVIEW_RUNNER,
    ENV_REVIEW_TIMEOUT_SEC,
    ENV_RUNNER,
    ENV_SANDBOX,
    ENV_WORKER_ROLE,
    ENV_WORKSPACE,
    ConfigError,
    HandoffMode,
    HostKind,
    RunnerKind,
    SandboxKind,
    WorkerRole,
    WorkspaceMode,
    normalize_git_url,
    validate_project_id,
)

# ----------------------------------------------------------------------
# YAML Reading / Writing Helpers
# ----------------------------------------------------------------------


def _read_yaml_mapping(file_path: Path, *, required: bool = True) -> dict[str, Any]:
    if not file_path.is_file():
        if required:
            raise ConfigError(f"Configuration file not found at {file_path}.")
        return {}
    try:
        raw_data: Any = yaml.safe_load(file_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {file_path}: {exc}") from exc

    if raw_data is None:
        return {}
    if not isinstance(raw_data, dict):
        raise ConfigError(f"Expected YAML mapping in {file_path}, got {type(raw_data).__name__}")
    return dict(raw_data)


def _merge_host_auth(base: Any, override: Any) -> Any:
    """Merge layered `host_auth` mappings when targeting the same provider; replace otherwise."""
    if override is None:
        return base
    if base is None:
        return override
    base_dict = base.model_dump(mode="python") if isinstance(base, BaseModel) else dict(base)
    over_dict = (
        override.model_dump(mode="python") if isinstance(override, BaseModel) else dict(override)
    )
    over_provider = over_dict.get("provider")
    base_provider = base_dict.get("provider")
    if over_provider and base_provider and str(over_provider) != str(base_provider):
        return over_dict
    merged = dict(base_dict)
    for key, val in over_dict.items():
        if val is not None:
            merged[key] = val
    return merged


def _merge_review_policy(base: Any, override: Any) -> Any:
    """Merge layered `review_policy` mappings, preserving unset fields from lower layers."""
    if override is None:
        return base
    if base is None:
        if isinstance(override, BaseModel):
            return override.model_dump(mode="python")
        return dict(override)
    base_dict = base.model_dump(mode="python") if isinstance(base, BaseModel) else dict(base)
    over_dict = (
        override.model_dump(mode="python", exclude_unset=True)
        if isinstance(override, BaseModel)
        else dict(override)
    )
    merged = dict(base_dict)
    for key, val in over_dict.items():
        if val is not None:
            merged[key] = val
    return merged


def _merge_orca_config(base: Any, override: Any) -> Any:
    """Merge layered `orca` mappings, preserving unset fields from lower layers."""
    if override is None:
        return base
    if base is None:
        if isinstance(override, BaseModel):
            return override.model_dump(mode="python")
        return dict(override)
    base_dict = base.model_dump(mode="python") if isinstance(base, BaseModel) else dict(base)
    over_dict = (
        override.model_dump(mode="python", exclude_unset=True)
        if isinstance(override, BaseModel)
        else dict(override)
    )
    merged = dict(base_dict)
    for key, val in over_dict.items():
        if val is not None:
            merged[key] = val
    return merged


def apply_env_overrides(
    config: ProjectConfig,
    env: Mapping[str, str] | None = None,
) -> ProjectConfig:
    """Apply transient per-machine environment overrides without mutating YAML on disk."""
    source = os.environ if env is None else env
    updates: dict[str, Any] = {}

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
            updates["review_runner"] = RunnerKind(raw_review_runner)
        except ValueError as exc:
            valid = ", ".join(item.value for item in RunnerKind)
            raise ConfigError(
                f"Invalid {ENV_REVIEW_RUNNER}={raw_review_runner!r}; expected one of: {valid}"
            ) from exc

    raw_host = source.get(ENV_HOST, "").strip().lower()
    if raw_host:
        try:
            updates["host"] = HostKind(raw_host)
        except ValueError as exc:
            valid = ", ".join(item.value for item in HostKind)
            raise ConfigError(f"Invalid {ENV_HOST}={raw_host!r}; expected one of: {valid}") from exc

    raw_model = source.get(ENV_ANTIGRAVITY_MODEL, "").strip()
    if raw_model:
        updates["antigravity_model"] = raw_model

    raw_repo_path = source.get(ENV_REPO_PATH, "").strip()
    if raw_repo_path:
        updates["repo_path"] = raw_repo_path

    raw_owner = source.get(ENV_OWNER, "").strip()
    if raw_owner:
        updates["owner_filter"] = raw_owner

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
        (ENV_CODING_TIMEOUT_SEC, "coding_timeout_sec", 30, 7200),
        (ENV_REVIEW_TIMEOUT_SEC, "review_timeout_sec", 30, 7200),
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

    if not updates:
        return config
    return config.model_copy(update=updates)


def load_config(
    repo_root: Path,
    *,
    apply_overrides: bool = True,
    env: Mapping[str, str] | None = None,
) -> ProjectConfig:
    """Load and validate `.forgecruise/config.yaml` from `repo_root` (single-repo mode)."""
    cfg_path = config_file_path(repo_root)
    if not cfg_path.is_file():
        raise ConfigError(
            f"Configuration file not found at {cfg_path}. Run `forgecruise init` first."
        )
    raw_data = _read_yaml_mapping(cfg_path, required=True)
    if apply_overrides:
        local_cfg = load_local_overrides(repo_root)
        for global_key in _LOCAL_GLOBAL_OVERRIDE_FIELDS:
            val = getattr(local_cfg, global_key)
            if val is not None:
                if global_key == "host_auth":
                    raw_data[global_key] = _merge_host_auth(raw_data.get(global_key), val)
                elif global_key == "review_policy":
                    raw_data[global_key] = _merge_review_policy(raw_data.get(global_key), val)
                elif global_key == "orca":
                    raw_data[global_key] = _merge_orca_config(raw_data.get(global_key), val)
                else:
                    raw_data[global_key] = val
    try:
        loaded = ProjectConfig.model_validate(raw_data)
    except ValidationError as exc:
        raise ConfigError(f"Invalid configuration in {cfg_path}: {exc}") from exc

    return apply_env_overrides(loaded, env=env) if apply_overrides else loaded


def save_config(repo_root: Path, config: ProjectConfig) -> Path:
    """Write `config` to `.forgecruise/config.yaml` and ensure `.forgecruise/state` exists."""
    cfg_path = config_file_path(repo_root)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    state_dir_path(repo_root).mkdir(parents=True, exist_ok=True)
    payload = config.model_dump(mode="json", exclude_none=True)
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
    payload = config.model_dump(mode="json", exclude_none=True)
    rendered = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    ws_path.write_text(rendered, encoding="utf-8")
    return ws_path


def load_local_overrides(workspace_root: Path) -> LocalOverridesConfig:
    """Load optional gitignored `.forgecruise/local.yaml` overrides."""
    local_path = local_overrides_path(workspace_root)
    if not local_path.is_file():
        return LocalOverridesConfig()
    raw_data = _read_yaml_mapping(local_path, required=False)
    try:
        return LocalOverridesConfig.model_validate(raw_data)
    except ValidationError as exc:
        raise ConfigError(f"Invalid local override file in {local_path}: {exc}") from exc


def save_project_config(project_dir: Path, config: ProjectConfig) -> Path:
    """Write a project's `config.yaml` inside `project_dir` (omitting `None` fields)."""
    project_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = project_config_path(project_dir)
    payload = config.model_dump(mode="json", exclude_none=True)
    rendered = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    cfg_path.write_text(rendered, encoding="utf-8")
    return cfg_path


def list_workspace_projects(workspace_root: Path) -> list[str]:
    """Return sorted project IDs registered under `workspace_root / projects_dir`."""
    ws_cfg = load_workspace_config(workspace_root)
    projects_root = workspace_root / ws_cfg.projects_dir
    if not projects_root.is_dir():
        return []
    found: list[str] = []
    for entry in sorted(projects_root.iterdir(), key=lambda p: p.name):
        if (
            entry.is_dir()
            and not entry.name.startswith(".")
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


def _read_origin_from_git_config(start_path: Path) -> str | None:
    current = start_path.resolve()
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        git_entry = candidate / ".git"
        git_cfg: Path | None = None
        if git_entry.is_dir():
            git_cfg = git_entry / "config"
        elif git_entry.is_file():
            text = git_entry.read_text(encoding="utf-8", errors="ignore").strip()
            if text.startswith("gitdir:"):
                gitdir = Path(text.split(":", 1)[1].strip())
                if not gitdir.is_absolute():
                    gitdir = (candidate / gitdir).resolve()
                # Worktree gitdir points to .git/worktrees/<name>; common dir has config
                commondir_file = gitdir / "commondir"
                if commondir_file.is_file():
                    common = Path(commondir_file.read_text(encoding="utf-8").strip())
                    if not common.is_absolute():
                        common = (gitdir / common).resolve()
                    git_cfg = common / "config"
                else:
                    git_cfg = gitdir / "config"
        if git_cfg is not None and git_cfg.is_file():
            in_origin = False
            for raw_line in git_cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw_line.strip()
                if line.startswith("[") and line.endswith("]"):
                    in_origin = line.lower() == '[remote "origin"]'
                    continue
                if in_origin and line.lower().startswith("url"):
                    _, _, value = line.partition("=")
                    url = value.strip()
                    if url:
                        return url
            return None
    return None


def detect_git_origin_url(start_path: Path) -> str | None:
    """Return `origin` remote URL for the Git repo containing `start_path`, or None."""
    # Try parsing .git/config directly first (zero subprocess overhead & sandbox-safe)
    from_file = _read_origin_from_git_config(start_path)
    if from_file:
        return from_file

    git_bin = shutil.which("git")
    if not git_bin:
        return None
    cwd = start_path.resolve()
    if cwd.is_file():
        cwd = cwd.parent
    if not cwd.is_dir():
        return None
    proc = subprocess.run(
        [git_bin, "-c", "core.hooksPath=/dev/null", "remote", "get-url", "origin"],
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
    if project_config_path(projects_root / candidate).is_file():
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
    ws_cfg = load_workspace_config(ws_root)
    clean_id = validate_project_id(project_id)
    proj_dir = project_dir_path(ws_root, ws_cfg, clean_id)
    proj_cfg_file = project_config_path(proj_dir)
    if not proj_cfg_file.is_file():
        available = list_workspace_projects(ws_root)
        hint = f" Available projects: {', '.join(available)}." if available else ""
        raise ConfigError(f"Project {clean_id!r} not found at {proj_cfg_file}.{hint}")

    # Layer 1: workspace shared defaults
    merged: dict[str, Any] = {
        key: value
        for key, value in ws_cfg.model_dump(mode="python").items()
        if key in _SHARED_WORKSPACE_FIELDS
    }
    merged["project_name"] = clean_id

    # Layer 2: per-project config.yaml
    proj_raw = _read_yaml_mapping(proj_cfg_file, required=True)
    for key, val in proj_raw.items():
        if key == "host_auth":
            merged[key] = _merge_host_auth(merged.get(key), val)
        elif key == "review_policy":
            merged[key] = _merge_review_policy(merged.get(key), val)
        elif key == "orca":
            merged[key] = _merge_orca_config(merged.get(key), val)
        else:
            merged[key] = val
    repo_path_anchor = proj_dir

    # Layer 3: optional gitignored .forgecruise/local.yaml
    if apply_overrides:
        local_cfg = load_local_overrides(ws_root)
        for global_key in _LOCAL_GLOBAL_OVERRIDE_FIELDS:
            val = getattr(local_cfg, global_key)
            if val is not None:
                if global_key == "host_auth":
                    merged[global_key] = _merge_host_auth(merged.get(global_key), val)
                elif global_key == "review_policy":
                    merged[global_key] = _merge_review_policy(merged.get(global_key), val)
                elif global_key == "orca":
                    merged[global_key] = _merge_orca_config(merged.get(global_key), val)
                else:
                    merged[global_key] = val
        proj_local = local_cfg.projects.get(clean_id)
        if proj_local is not None:
            for field_name in _LOCAL_PROJECT_OVERRIDE_FIELDS:
                val = getattr(proj_local, field_name)
                if val is not None:
                    if field_name == "host_auth":
                        merged[field_name] = _merge_host_auth(merged.get(field_name), val)
                    elif field_name == "review_policy":
                        merged[field_name] = _merge_review_policy(merged.get(field_name), val)
                    elif field_name == "orca":
                        merged[field_name] = _merge_orca_config(merged.get(field_name), val)
                    else:
                        merged[field_name] = val
                    if field_name == "repo_path":
                        repo_path_anchor = ws_root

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

    specs_root = specs_root_path(proj_dir, effective)
    p_state = project_state_dir(ws_root, clean_id)
    return WorkspaceContext(
        mode=WorkspaceMode.MULTI_PROJECT,
        workspace_root=ws_root,
        control_root=proj_dir,
        project_id=clean_id,
        config=effective,
        workspace_config=ws_cfg,
        specs_root=specs_root,
        lessons_dir=specs_root / "lessons",
        state_dir=p_state,
        runtime_db=p_state / "runtime.db",
        worktrees_dir=p_state / "worktrees",
        managed_repo_dir=m_repo_dir,
        target_repo=target_repo,
        is_managed_checkout=is_managed,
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

    # 1. Check multi-project workspace at/above `start`
    ws_root = find_workspace_root(start)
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

    # 2. Check standalone single-repo mode at/above `start`
    single_root = find_single_repo_root(start)
    if single_root is not None:
        cfg = load_config(single_root, apply_overrides=apply_overrides, env=source_env)
        specs_root = specs_root_path(single_root, cfg)
        s_dir = state_dir_path(single_root)
        target_repo = repo_override.expanduser().resolve() if repo_override else single_root
        if not repo_override and apply_overrides:
            env_repo = source_env.get(ENV_REPO_PATH, "").strip()
            if env_repo:
                target_repo = Path(env_repo).expanduser().resolve()
            elif cfg.repo_path:
                target_repo = _resolve_path_entry(cfg.repo_path, anchor=single_root)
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
            worktrees_dir=worktrees_dir_path(single_root),
            managed_repo_dir=None,
            target_repo=target_repo,
            is_managed_checkout=False,
        )

    # 3. Fallback to machine-local default workspace hint (ONLY when --path was NOT explicit)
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
