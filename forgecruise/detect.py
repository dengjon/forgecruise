"""Read-only runner capability prober and trusted repository environment detector.

This module provides a strictly read-only, zero-network foundation for solo mode:
1. Bounded, cached CLI capability probing (`probe_runner_capabilities`) using `--help` /
   `--version` under a sanitized environment that strips host toolchain overrides and secrets.
2. Hook-disabled Git precondition checks, raw `.forgecruise/config.yaml` key inspection,
   static verification command discovery, and Python import-origin shadowing detection
   (`detect_solo_environment` and `check_python_import_shadowing`).
"""

from __future__ import annotations

import ast
import configparser
import json
import os
import re
import shlex
import shutil
import threading
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import yaml
from pydantic import BaseModel, ConfigDict, Field

from forgecruise.config import RunnerKind
from forgecruise.models import validate_git_branch_name
from forgecruise.workspace import (
    SENSITIVE_ENV_KEYS,
    build_sanitized_env,
    run_subprocess_bounded,
)

PROBE_TIMEOUT_SEC: float = 5.0

HOST_TOOLCHAIN_ENV_EXCLUSIONS: frozenset[str] = frozenset(
    {
        "CARGO_HOME",
        "GOPATH",
        "RUSTUP_HOME",
    }
)

_MAX_STATIC_READ_BYTES: int = 1024 * 1024
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_MAKEFILE_TEST_TARGET_RE = re.compile(r"^test\s*:(?!=)", re.MULTILINE)
_PTH_IMPORT_RE = re.compile(r"^\s*import\s+([A-Za-z_][A-Za-z0-9_]*)")
_SENSITIVE_KEY_SUBSTRINGS: tuple[str, ...] = ("API_KEY", "SECRET", "TOKEN", "PASSWORD")

_SKIP_SCAN_DIRS: frozenset[str] = frozenset(
    {
        "__pycache__",
        "build",
        "dist",
        "docs",
        "examples",
        "fixtures",
        "node_modules",
        "scripts",
        "target",
        "testdata",
        "tests",
        "vendor",
        "venv",
    }
)

_MONOREPO_CONTAINER_DIRS: frozenset[str] = frozenset(
    {
        "apps",
        "backend",
        "crates",
        "frontend",
        "libs",
        "modules",
        "packages",
        "services",
    }
)

_NODE_LOCKFILES: tuple[tuple[str, str], ...] = (
    ("package-lock.json", "npm test"),
    ("pnpm-lock.yaml", "pnpm test"),
    ("yarn.lock", "yarn test"),
    ("bun.lockb", "bun test"),
    ("bun.lock", "bun test"),
)

_PYTHON_LOCKFILES: tuple[tuple[str, str], ...] = (
    ("uv.lock", "uv run pytest -q"),
    ("poetry.lock", "poetry run pytest -q"),
    ("pdm.lock", "pdm run pytest -q"),
    ("Pipfile.lock", "pipenv run pytest -q"),
)


class RunnerCapabilities(BaseModel):
    """Probed CLI capability summary for a coding/review runner."""

    model_config = ConfigDict(extra="forbid")

    runner: str
    binary: str | None = None
    version: str | None = None
    available: bool = False
    coding_flags: list[str] = Field(default_factory=list)
    review_flags: list[str] = Field(default_factory=list)
    supports_readonly_review: bool = False
    requires_explicit_consent: bool = False
    error: str | None = None


class DetectedVerifyCandidate(BaseModel):
    """Static read-only verification command candidate discovered from repo manifests."""

    model_config = ConfigDict(extra="forbid")

    command: str = Field(min_length=1)
    source: str = Field(min_length=1)
    trust_required: bool = True
    warnings: list[str] = Field(default_factory=list)


class DetectedSoloEnvironment(BaseModel):
    """Read-only repository, config, verify, and runner environment summary for solo mode."""

    model_config = ConfigDict(extra="forbid")

    repo_root: Path | None = None
    git_common_dir: Path | None = None
    base_branch: str | None = None
    base_sha: str | None = None
    is_dirty: bool = False
    precondition_error: str | None = None
    explicit_config_keys: list[str] = Field(default_factory=list)
    explicit_runner: str | None = None
    explicit_review_runner: str | None = None
    explicit_verify_cmd: str | None = None
    explicit_protected_paths: list[str] | None = None
    verify_candidates: list[DetectedVerifyCandidate] = Field(default_factory=list)
    ambiguous_candidates: list[DetectedVerifyCandidate] = Field(default_factory=list)
    recommended_verify: DetectedVerifyCandidate | None = None
    recommended_runner: str | None = None
    recommended_review_runner: str | None = None
    runner_capabilities: dict[str, RunnerCapabilities] = Field(default_factory=dict)
    python_import_warnings: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class _ProbeCommandResult:
    """Internal result wrapper for bounded read-only probe/git subprocesses."""

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


_PROBE_CACHE_LOCK = threading.Lock()
_PROBE_CACHE: dict[tuple[str, str], RunnerCapabilities] = {}


def clear_runner_capability_cache() -> None:
    """Clear the process-wide runner capability probe cache (primarily for tests)."""
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE.clear()


def strip_host_toolchain_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of `env` excluding host `CARGO_HOME`, `GOPATH`, and `RUSTUP_HOME`."""
    return {key: val for key, val in env.items() if key not in HOST_TOOLCHAIN_ENV_EXCLUSIONS}


def _is_sensitive_env_key(key: str) -> bool:
    upper = key.upper()
    if key in SENSITIVE_ENV_KEYS or upper in SENSITIVE_ENV_KEYS:
        return True
    return any(part in upper for part in _SENSITIVE_KEY_SUBSTRINGS)


def build_probe_env(
    base_env: Mapping[str, str] | None = None,
    *,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a minimal sanitized environment for read-only CLI probes and Git queries.

    Never forwards host `CARGO_HOME`, `GOPATH`, `RUSTUP_HOME`, proxy variables,
    or API keys/tokens, and disables CLI auto-update checks to prevent network traffic.
    """
    raw_source = dict(os.environ) if base_env is None else dict(base_env)
    sanitized = build_sanitized_env(
        base_env=strip_host_toolchain_env(raw_source),
        include_engine_python=False,
    )
    sanitized["NO_COLOR"] = "1"
    sanitized["AGY_CLI_DISABLE_AUTO_UPDATE"] = "1"

    if extra_env:
        for key, value in extra_env.items():
            if key in HOST_TOOLCHAIN_ENV_EXCLUSIONS or _is_sensitive_env_key(key):
                continue
            sanitized[key] = value

    return {
        key: value
        for key, value in sanitized.items()
        if key not in HOST_TOOLCHAIN_ENV_EXCLUSIONS and not _is_sensitive_env_key(key)
    }


def _run_probe_command(
    argv: list[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout_sec: float = PROBE_TIMEOUT_SEC,
) -> _ProbeCommandResult:
    """Execute a bounded read-only subprocess with process-group cleanup."""
    effective_env = build_probe_env() if env is None else strip_host_toolchain_env(env)
    try:
        bounded = run_subprocess_bounded(
            argv,
            cwd=cwd,
            env=effective_env,
            timeout_sec=timeout_sec,
            supervise=False,
        )
    except OSError as exc:
        return _ProbeCommandResult(returncode=127, stdout="", stderr=str(exc), timed_out=False)
    return _ProbeCommandResult(
        returncode=bounded.returncode,
        stdout=bounded.stdout,
        stderr=bounded.stderr,
        timed_out=bounded.timed_out,
    )


def _strip_ansi(text: str) -> str:
    return _ANSI_ESCAPE_RE.sub("", text)


def _first_nonempty_line(stdout: str, stderr: str = "") -> str | None:
    for block in (stdout, stderr):
        cleaned = _strip_ansi(block)
        for line in cleaned.splitlines():
            stripped = line.strip()
            if stripped:
                return stripped
    return None


def _has_cli_token(text: str, token: str) -> bool:
    """Return True when `token` appears as a standalone CLI flag or option value."""
    pattern = rf"(?<![\w-]){re.escape(token)}(?![\w-])"
    return re.search(pattern, text) is not None


def _resolve_executable(requested: str) -> str | None:
    """Resolve an executable path via filesystem check or `PATH` lookup."""
    cleaned = requested.strip()
    if not cleaned:
        return None
    if os.sep in cleaned or (os.altsep is not None and os.altsep in cleaned):
        candidate = Path(cleaned).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate.resolve())
        return None
    found = shutil.which(cleaned)
    return str(Path(found).resolve()) if found else None


def _normalize_runner_kind(runner_kind: str | RunnerKind) -> str:
    raw = runner_kind.value if isinstance(runner_kind, RunnerKind) else str(runner_kind)
    normalized = raw.strip().lower()
    if normalized == "agy":
        return RunnerKind.ANTIGRAVITY.value
    return normalized


def _probe_codex(resolved_bin: str) -> RunnerCapabilities:
    env = build_probe_env()
    ver_res = _run_probe_command(
        [resolved_bin, "--version"], env=env, timeout_sec=PROBE_TIMEOUT_SEC
    )
    if ver_res.timed_out:
        return RunnerCapabilities(
            runner=RunnerKind.CODEX.value,
            binary=resolved_bin,
            available=False,
            error=f"Timed out probing `codex --version` ({PROBE_TIMEOUT_SEC:.0f}s limit)",
        )
    version = (
        _first_nonempty_line(ver_res.stdout, ver_res.stderr) if ver_res.returncode == 0 else None
    )

    help_res = _run_probe_command(
        [resolved_bin, "exec", "--help"],
        env=env,
        timeout_sec=PROBE_TIMEOUT_SEC,
    )
    if help_res.timed_out:
        return RunnerCapabilities(
            runner=RunnerKind.CODEX.value,
            binary=resolved_bin,
            version=version,
            available=False,
            error=f"Timed out probing `codex exec --help` ({PROBE_TIMEOUT_SEC:.0f}s limit)",
        )
    if help_res.returncode != 0:
        detail = _first_nonempty_line(help_res.stderr, help_res.stdout) or (
            f"exit {help_res.returncode}"
        )
        return RunnerCapabilities(
            runner=RunnerKind.CODEX.value,
            binary=resolved_bin,
            version=version,
            available=False,
            error=f"`codex exec --help` failed: {detail}",
        )

    help_text = _strip_ansi(f"{help_res.stdout}\n{help_res.stderr}")
    has_sandbox = _has_cli_token(help_text, "--sandbox")
    has_workspace_write = _has_cli_token(help_text, "workspace-write")
    has_read_only = _has_cli_token(help_text, "read-only")
    has_approve_for_me = _has_cli_token(help_text, "--approve-for-me")
    has_ephemeral = _has_cli_token(help_text, "--ephemeral")
    has_ignore_rules = _has_cli_token(help_text, "--ignore-rules")
    has_full_auto = _has_cli_token(help_text, "--full-auto")

    errors: list[str] = []
    coding_flags: list[str] = []
    if has_sandbox and has_workspace_write and has_approve_for_me:
        coding_flags = ["--sandbox", "workspace-write", "--approve-for-me"]
        if has_ephemeral:
            coding_flags.append("--ephemeral")
    elif has_full_auto:
        coding_flags = ["--full-auto"]
    else:
        errors.append(
            "Unsupported `codex exec` coding flags: `--help` advertises neither "
            "`--sandbox workspace-write --approve-for-me` nor `--full-auto`."
        )

    review_flags: list[str] = []
    supports_readonly_review = False
    if has_sandbox and has_read_only:
        supports_readonly_review = True
        review_flags = ["--sandbox", "read-only"]
        if has_ephemeral:
            review_flags.append("--ephemeral")
        if has_ignore_rules:
            review_flags.append("--ignore-rules")
    else:
        errors.append(
            "Codex read-only review sandbox is unavailable: `--help` does not advertise "
            "`--sandbox` with `read-only`."
        )

    available = bool(coding_flags)
    return RunnerCapabilities(
        runner=RunnerKind.CODEX.value,
        binary=resolved_bin,
        version=version,
        available=available,
        coding_flags=coding_flags,
        review_flags=review_flags,
        supports_readonly_review=supports_readonly_review,
        requires_explicit_consent=False,
        error="; ".join(errors) if errors else None,
    )


def _probe_antigravity(resolved_bin: str) -> RunnerCapabilities:
    env = build_probe_env()
    ver_res = _run_probe_command(
        [resolved_bin, "--version"], env=env, timeout_sec=PROBE_TIMEOUT_SEC
    )
    if ver_res.timed_out:
        return RunnerCapabilities(
            runner=RunnerKind.ANTIGRAVITY.value,
            binary=resolved_bin,
            available=False,
            requires_explicit_consent=True,
            error=f"Timed out probing `agy --version` ({PROBE_TIMEOUT_SEC:.0f}s limit)",
        )
    version = (
        _first_nonempty_line(ver_res.stdout, ver_res.stderr) if ver_res.returncode == 0 else None
    )

    help_res = _run_probe_command([resolved_bin, "--help"], env=env, timeout_sec=PROBE_TIMEOUT_SEC)
    if help_res.timed_out:
        return RunnerCapabilities(
            runner=RunnerKind.ANTIGRAVITY.value,
            binary=resolved_bin,
            version=version,
            available=False,
            requires_explicit_consent=True,
            error=f"Timed out probing `agy --help` ({PROBE_TIMEOUT_SEC:.0f}s limit)",
        )
    if help_res.returncode != 0:
        detail = _first_nonempty_line(help_res.stderr, help_res.stdout) or (
            f"exit {help_res.returncode}"
        )
        return RunnerCapabilities(
            runner=RunnerKind.ANTIGRAVITY.value,
            binary=resolved_bin,
            version=version,
            available=False,
            requires_explicit_consent=True,
            error=f"`agy --help` failed: {detail}",
        )

    help_text = _strip_ansi(f"{help_res.stdout}\n{help_res.stderr}")
    has_skip_perms = _has_cli_token(help_text, "--dangerously-skip-permissions")
    has_sandbox = _has_cli_token(help_text, "--sandbox")

    errors: list[str] = []
    coding_flags: list[str] = []
    if has_skip_perms:
        coding_flags = ["--dangerously-skip-permissions"]
    else:
        errors.append(
            "Antigravity CLI does not advertise `--dangerously-skip-permissions` for "
            "non-interactive coding mode."
        )

    review_flags: list[str] = []
    supports_readonly_review = False
    if has_sandbox:
        supports_readonly_review = True
        review_flags = ["--sandbox"]
    else:
        errors.append("Antigravity CLI does not advertise `--sandbox` for review mode.")

    return RunnerCapabilities(
        runner=RunnerKind.ANTIGRAVITY.value,
        binary=resolved_bin,
        version=version,
        available=bool(coding_flags),
        coding_flags=coding_flags,
        review_flags=review_flags,
        supports_readonly_review=supports_readonly_review,
        requires_explicit_consent=True,
        error="; ".join(errors) if errors else None,
    )


def probe_runner_capabilities(
    runner_kind: str | RunnerKind,
    *,
    binary: str | None = None,
    bypass_cache: bool = False,
) -> RunnerCapabilities:
    """Probe CLI capabilities for a runner via bounded read-only `--help`/`--version` calls.

    Results are cached per `(canonical_runner, resolved_binary)` unless `bypass_cache=True`.
    """
    canonical = _normalize_runner_kind(runner_kind)

    if canonical == RunnerKind.MOCK.value:
        return RunnerCapabilities(
            runner=RunnerKind.MOCK.value,
            binary=None,
            version="builtin",
            available=True,
            coding_flags=[],
            review_flags=[],
            supports_readonly_review=True,
            requires_explicit_consent=False,
            error=None,
        )

    if canonical == RunnerKind.CODEX.value:
        requested_bin = (binary or "codex").strip() or "codex"
        resolved = _resolve_executable(requested_bin)
        cache_key = (canonical, resolved or f"missing:{requested_bin}")
        if not bypass_cache:
            with _PROBE_CACHE_LOCK:
                cached = _PROBE_CACHE.get(cache_key)
                if cached is not None:
                    return cached.model_copy(deep=True)
        if resolved is None:
            result = RunnerCapabilities(
                runner=canonical,
                binary=None,
                available=False,
                requires_explicit_consent=False,
                error=f"Codex binary {requested_bin!r} not found in PATH",
            )
        else:
            result = _probe_codex(resolved)
        with _PROBE_CACHE_LOCK:
            _PROBE_CACHE[cache_key] = result.model_copy(deep=True)
        return result

    if canonical == RunnerKind.ANTIGRAVITY.value:
        requested_bin = (binary or "agy").strip() or "agy"
        resolved = _resolve_executable(requested_bin)
        cache_key = (canonical, resolved or f"missing:{requested_bin}")
        if not bypass_cache:
            with _PROBE_CACHE_LOCK:
                cached = _PROBE_CACHE.get(cache_key)
                if cached is not None:
                    return cached.model_copy(deep=True)
        if resolved is None:
            result = RunnerCapabilities(
                runner=canonical,
                binary=None,
                available=False,
                requires_explicit_consent=True,
                error=f"Antigravity binary {requested_bin!r} not found in PATH",
            )
        else:
            result = _probe_antigravity(resolved)
        with _PROBE_CACHE_LOCK:
            _PROBE_CACHE[cache_key] = result.model_copy(deep=True)
        return result

    return RunnerCapabilities(
        runner=canonical or "unknown",
        binary=None,
        available=False,
        requires_explicit_consent=False,
        error=f"Unsupported runner kind for capability probe: {runner_kind!r}",
    )


def _run_git_readonly(
    git_bin: str,
    args: list[str],
    *,
    cwd: Path,
    timeout_sec: float = PROBE_TIMEOUT_SEC,
) -> _ProbeCommandResult:
    """Run a strictly read-only, hook-disabled Git command."""
    return _run_probe_command(
        [
            git_bin,
            "--no-optional-locks",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            *args,
        ],
        cwd=cwd,
        env=build_probe_env(),
        timeout_sec=timeout_sec,
    )


def _read_bounded_text(path: Path, *, repo_root: Path) -> str | None:
    """Safely read a regular text file within `repo_root` without following escaping symlinks."""
    try:
        if not path.is_file():
            return None
        resolved = path.resolve()
        if not resolved.is_relative_to(repo_root.resolve()):
            return None
        if resolved.stat().st_size > _MAX_STATIC_READ_BYTES:
            return None
        return resolved.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _inspect_explicit_config(
    repo_root: Path,
    warnings: list[str],
) -> tuple[list[str], str | None, str | None, str | None, list[str] | None]:
    """Read raw `.forgecruise/config.yaml` keys without hydrating Pydantic defaults."""
    config_path = repo_root / ".forgecruise" / "config.yaml"
    if not config_path.exists():
        return [], None, None, None, None

    raw_text = _read_bounded_text(config_path, repo_root=repo_root)
    if raw_text is None:
        warnings.append(f"Unable to read {config_path.relative_to(repo_root)} safely.")
        return [], None, None, None, None

    try:
        parsed: Any = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        warnings.append(f"Invalid YAML in .forgecruise/config.yaml: {exc}")
        return [], None, None, None, None

    if parsed is None:
        return [], None, None, None, None
    if not isinstance(parsed, dict):
        warnings.append("Invalid .forgecruise/config.yaml: top-level document must be a mapping.")
        return [], None, None, None, None

    explicit_keys = sorted(str(key) for key in parsed)

    explicit_runner: str | None = None
    if "runner" in parsed and parsed["runner"] is not None:
        raw_runner = str(parsed["runner"]).strip().lower()
        explicit_runner = _normalize_runner_kind(raw_runner) if raw_runner else None

    explicit_review_runner: str | None = None
    if "review_runner" in parsed and parsed["review_runner"] is not None:
        raw_review = str(parsed["review_runner"]).strip().lower()
        explicit_review_runner = _normalize_runner_kind(raw_review) if raw_review else None

    explicit_verify_cmd: str | None = None
    if "default_verify_cmd" in parsed and parsed["default_verify_cmd"] is not None:
        raw_verify = str(parsed["default_verify_cmd"]).strip()
        explicit_verify_cmd = raw_verify or None

    explicit_protected_paths: list[str] | None = None
    if "protected_paths" in parsed and parsed["protected_paths"] is not None:
        raw_protected = parsed["protected_paths"]
        if isinstance(raw_protected, list):
            explicit_protected_paths = [
                str(item).strip() for item in raw_protected if str(item).strip()
            ]
        else:
            warnings.append(
                "Ignoring non-list `protected_paths` entry in .forgecruise/config.yaml."
            )

    return (
        explicit_keys,
        explicit_runner,
        explicit_review_runner,
        explicit_verify_cmd,
        explicit_protected_paths,
    )


def _pyproject_mentions_pytest(parsed: dict[str, Any]) -> bool:
    tool = parsed.get("tool")
    if isinstance(tool, dict):
        if "pytest" in tool:
            return True
        poetry = tool.get("poetry")
        if isinstance(poetry, dict):
            dev_deps = poetry.get("dev-dependencies")
            if isinstance(dev_deps, dict) and any(str(dep).lower() == "pytest" for dep in dev_deps):
                return True
            groups = poetry.get("group")
            if isinstance(groups, dict):
                for group_val in groups.values():
                    if isinstance(group_val, dict):
                        g_deps = group_val.get("dependencies")
                        if isinstance(g_deps, dict) and any(
                            str(dep).lower() == "pytest" for dep in g_deps
                        ):
                            return True

    project = parsed.get("project")
    if isinstance(project, dict):
        opt_deps = project.get("optional-dependencies")
        if isinstance(opt_deps, dict):
            for dep_list in opt_deps.values():
                if isinstance(dep_list, list) and any(
                    re.match(r"^\s*pytest(?:[^A-Za-z0-9_-]|$)", str(item), re.IGNORECASE)
                    for item in dep_list
                ):
                    return True

    dep_groups = parsed.get("dependency-groups")
    if isinstance(dep_groups, dict):
        for dep_list in dep_groups.values():
            if isinstance(dep_list, list) and any(
                re.match(r"^\s*pytest(?:[^A-Za-z0-9_-]|$)", str(item), re.IGNORECASE)
                for item in dep_list
            ):
                return True

    return False


def _pyproject_uses_src_layout(parsed: dict[str, Any]) -> bool:
    tool = parsed.get("tool")
    if not isinstance(tool, dict):
        return False

    setuptools_cfg = tool.get("setuptools")
    if isinstance(setuptools_cfg, dict):
        pkg_dir = setuptools_cfg.get("package-dir")
        if isinstance(pkg_dir, dict) and any(
            str(val).strip().strip("/") == "src" for val in pkg_dir.values()
        ):
            return True
        pkgs = setuptools_cfg.get("packages")
        if isinstance(pkgs, dict):
            find_cfg = pkgs.get("find")
            if isinstance(find_cfg, dict):
                where = find_cfg.get("where")
                if isinstance(where, list) and any(
                    str(item).strip().strip("/") == "src" for item in where
                ):
                    return True

    poetry_cfg = tool.get("poetry")
    if isinstance(poetry_cfg, dict):
        pkgs = poetry_cfg.get("packages")
        if isinstance(pkgs, list) and any(
            isinstance(item, dict) and str(item.get("from", "")).strip().strip("/") == "src"
            for item in pkgs
        ):
            return True

    hatch_cfg = tool.get("hatch")
    if isinstance(hatch_cfg, dict):
        build_cfg = hatch_cfg.get("build")
        if isinstance(build_cfg, dict):
            targets = build_cfg.get("targets")
            if isinstance(targets, dict):
                for target_val in targets.values():
                    if isinstance(target_val, dict):
                        packages = target_val.get("packages")
                        if isinstance(packages, list) and any(
                            str(p).strip().startswith("src/") for p in packages
                        ):
                            return True

    return False


def _has_python_tests_in_dir(base_dir: Path) -> bool:
    tests_dir = base_dir / "tests"
    if tests_dir.is_dir():
        return True
    try:
        for child in base_dir.iterdir():
            if child.is_file() and child.name.startswith("test_") and child.suffix == ".py":
                return True
    except OSError:
        return False
    return False


def _wrap_subdir_cmd(rel_dir: str | None, cmd: str) -> str:
    if not rel_dir:
        return cmd
    return f"(cd {shlex.quote(rel_dir)} && {cmd})"


def _prefix_source(rel_dir: str | None, source: str) -> str:
    if not rel_dir:
        return source
    return f"{rel_dir}/{source}"


def _discover_python_candidates(
    base_dir: Path,
    *,
    repo_root: Path,
    rel_dir: str | None,
    warnings: list[str],
) -> list[DetectedVerifyCandidate]:
    sources: list[str] = []
    has_pytest_signal = False

    pyproject_path = base_dir / "pyproject.toml"
    pyproject_text = _read_bounded_text(pyproject_path, repo_root=repo_root)
    if pyproject_text is not None:
        try:
            parsed = tomllib.loads(pyproject_text)
        except tomllib.TOMLDecodeError as exc:
            warnings.append(f"Failed to parse {_prefix_source(rel_dir, 'pyproject.toml')}: {exc}")
            parsed = {}
        if _pyproject_mentions_pytest(parsed) or _has_python_tests_in_dir(base_dir):
            has_pytest_signal = True
            sources.append(_prefix_source(rel_dir, "pyproject.toml"))

    pytest_ini_path = base_dir / "pytest.ini"
    if pytest_ini_path.is_file() and not pytest_ini_path.is_symlink():
        has_pytest_signal = True
        sources.append(_prefix_source(rel_dir, "pytest.ini"))

    setup_cfg_text = _read_bounded_text(base_dir / "setup.cfg", repo_root=repo_root)
    if setup_cfg_text is not None:
        parser = configparser.ConfigParser()
        try:
            parser.read_string(setup_cfg_text)
            if parser.has_section("tool:pytest"):
                has_pytest_signal = True
                sources.append(_prefix_source(rel_dir, "setup.cfg"))
        except configparser.Error:
            pass

    venv_pytest = base_dir / ".venv" / "bin" / "pytest"
    has_venv_pytest = venv_pytest.is_file()
    if has_venv_pytest and (has_pytest_signal or _has_python_tests_in_dir(base_dir)):
        has_pytest_signal = True
        sources.append(_prefix_source(rel_dir, ".venv"))

    if not has_pytest_signal:
        return []

    found_lockfiles = [
        (lock_name, lock_cmd)
        for lock_name, lock_cmd in _PYTHON_LOCKFILES
        if (base_dir / lock_name).is_file()
    ]
    if len(found_lockfiles) > 1 and not has_venv_pytest:
        base_source = sources[0] if sources else _prefix_source(rel_dir, "pyproject.toml")
        return [
            DetectedVerifyCandidate(
                command=_wrap_subdir_cmd(rel_dir, lock_cmd),
                source=f"{base_source} + {_prefix_source(rel_dir, lock_name)}",
                trust_required=True,
            )
            for lock_name, lock_cmd in found_lockfiles
        ]

    cmd = ".venv/bin/pytest -q" if has_venv_pytest else "pytest -q"
    return [
        DetectedVerifyCandidate(
            command=_wrap_subdir_cmd(rel_dir, cmd),
            source=" + ".join(sources),
            trust_required=True,
        )
    ]


def _is_npm_placeholder_test_script(script: str) -> bool:
    return "no test specified" in script.lower()


def _detect_node_package_manager_from_field(parsed: dict[str, Any]) -> str | None:
    raw = parsed.get("packageManager")
    if not isinstance(raw, str):
        return None
    name = raw.strip().lower().split("@", 1)[0]
    mapping = {
        "npm": "npm test",
        "pnpm": "pnpm test",
        "yarn": "yarn test",
        "bun": "bun test",
    }
    return mapping.get(name)


def _discover_node_candidates(
    base_dir: Path,
    *,
    repo_root: Path,
    rel_dir: str | None,
    warnings: list[str],
) -> list[DetectedVerifyCandidate]:
    pkg_path = base_dir / "package.json"
    pkg_text = _read_bounded_text(pkg_path, repo_root=repo_root)
    if pkg_text is None:
        return []

    try:
        parsed: Any = json.loads(pkg_text)
    except json.JSONDecodeError as exc:
        warnings.append(f"Failed to parse {_prefix_source(rel_dir, 'package.json')}: {exc}")
        return []

    if not isinstance(parsed, dict):
        return []

    scripts = parsed.get("scripts")
    if not isinstance(scripts, dict):
        return []

    raw_test = scripts.get("test")
    if not isinstance(raw_test, str) or not raw_test.strip():
        return []

    if _is_npm_placeholder_test_script(raw_test):
        warnings.append(
            f"Ignored default npm placeholder test script in "
            f"{_prefix_source(rel_dir, 'package.json')}."
        )
        return []

    lock_matches: list[tuple[str, str]] = []
    seen_commands: set[str] = set()
    for lock_name, lock_cmd in _NODE_LOCKFILES:
        if (base_dir / lock_name).is_file() and lock_cmd not in seen_commands:
            seen_commands.add(lock_cmd)
            lock_matches.append((lock_name, lock_cmd))

    pkg_source = _prefix_source(rel_dir, "package.json")
    if len(lock_matches) > 1:
        return [
            DetectedVerifyCandidate(
                command=_wrap_subdir_cmd(rel_dir, lock_cmd),
                source=f"{pkg_source} + {_prefix_source(rel_dir, lock_name)}",
                trust_required=True,
            )
            for lock_name, lock_cmd in lock_matches
        ]

    if len(lock_matches) == 1:
        lock_name, lock_cmd = lock_matches[0]
        return [
            DetectedVerifyCandidate(
                command=_wrap_subdir_cmd(rel_dir, lock_cmd),
                source=f"{pkg_source} + {_prefix_source(rel_dir, lock_name)}",
                trust_required=True,
            )
        ]

    pm_cmd = _detect_node_package_manager_from_field(parsed) or "npm test"
    return [
        DetectedVerifyCandidate(
            command=_wrap_subdir_cmd(rel_dir, pm_cmd),
            source=pkg_source,
            trust_required=True,
        )
    ]


def _discover_rust_candidates(
    base_dir: Path,
    *,
    repo_root: Path,
    rel_dir: str | None,
    warnings: list[str],
) -> tuple[list[DetectedVerifyCandidate], bool]:
    """Return `(candidates, is_cargo_workspace)` for `Cargo.toml` in `base_dir`."""
    cargo_path = base_dir / "Cargo.toml"
    cargo_text = _read_bounded_text(cargo_path, repo_root=repo_root)
    if cargo_text is None:
        return [], False
    try:
        parsed = tomllib.loads(cargo_text)
    except tomllib.TOMLDecodeError as exc:
        warnings.append(f"Failed to parse {_prefix_source(rel_dir, 'Cargo.toml')}: {exc}")
        return [], False

    is_workspace = isinstance(parsed.get("workspace"), dict)
    has_package = isinstance(parsed.get("package"), dict)
    if not (is_workspace or has_package):
        return [], False

    return (
        [
            DetectedVerifyCandidate(
                command=_wrap_subdir_cmd(rel_dir, "cargo test"),
                source=_prefix_source(rel_dir, "Cargo.toml"),
                trust_required=True,
            )
        ],
        is_workspace,
    )


def _discover_go_candidates(
    base_dir: Path,
    *,
    repo_root: Path,
    rel_dir: str | None,
) -> list[DetectedVerifyCandidate]:
    go_mod = base_dir / "go.mod"
    if _read_bounded_text(go_mod, repo_root=repo_root) is None:
        return []
    return [
        DetectedVerifyCandidate(
            command=_wrap_subdir_cmd(rel_dir, "go test ./..."),
            source=_prefix_source(rel_dir, "go.mod"),
            trust_required=True,
        )
    ]


def _discover_makefile_candidates(
    base_dir: Path,
    *,
    repo_root: Path,
    rel_dir: str | None,
) -> list[DetectedVerifyCandidate]:
    for name in ("Makefile", "GNUmakefile", "makefile"):
        makefile_path = base_dir / name
        text = _read_bounded_text(makefile_path, repo_root=repo_root)
        if text is None:
            continue
        if _MAKEFILE_TEST_TARGET_RE.search(text):
            return [
                DetectedVerifyCandidate(
                    command=_wrap_subdir_cmd(rel_dir, "make test"),
                    source=_prefix_source(rel_dir, name),
                    trust_required=True,
                )
            ]
        break
    return []


def _iter_monorepo_subdirs(repo_root: Path) -> list[tuple[str, Path]]:
    """Yield candidate subproject directories (depth 1, plus depth 2 under workspace roots)."""
    results: list[tuple[str, Path]] = []
    resolved_root = repo_root.resolve()
    try:
        top_entries = sorted(repo_root.iterdir(), key=lambda p: p.name)
    except OSError:
        return results

    for entry in top_entries:
        if entry.name.startswith(".") or entry.name in _SKIP_SCAN_DIRS:
            continue
        if entry.is_symlink() or not entry.is_dir():
            continue
        if not entry.resolve().is_relative_to(resolved_root):
            continue
        rel = entry.name
        results.append((rel, entry))
        if entry.name in _MONOREPO_CONTAINER_DIRS:
            try:
                nested_entries = sorted(entry.iterdir(), key=lambda p: p.name)
            except OSError:
                continue
            for nested in nested_entries:
                if nested.name.startswith(".") or nested.name in _SKIP_SCAN_DIRS:
                    continue
                if nested.is_symlink() or not nested.is_dir():
                    continue
                if not nested.resolve().is_relative_to(resolved_root):
                    continue
                results.append((f"{rel}/{nested.name}", nested))
    return results


def _discover_verify_candidates(
    repo_root: Path,
    warnings: list[str],
) -> tuple[
    list[DetectedVerifyCandidate],
    list[DetectedVerifyCandidate],
    DetectedVerifyCandidate | None,
]:
    """Statically discover verify candidates from root and monorepo subproject manifests."""
    candidates: list[DetectedVerifyCandidate] = []
    candidates.extend(
        _discover_python_candidates(repo_root, repo_root=repo_root, rel_dir=None, warnings=warnings)
    )
    candidates.extend(
        _discover_node_candidates(repo_root, repo_root=repo_root, rel_dir=None, warnings=warnings)
    )
    root_rust, root_is_cargo_workspace = _discover_rust_candidates(
        repo_root, repo_root=repo_root, rel_dir=None, warnings=warnings
    )
    candidates.extend(root_rust)
    candidates.extend(_discover_go_candidates(repo_root, repo_root=repo_root, rel_dir=None))
    candidates.extend(_discover_makefile_candidates(repo_root, repo_root=repo_root, rel_dir=None))

    for rel_dir, sub_dir in _iter_monorepo_subdirs(repo_root):
        candidates.extend(
            _discover_python_candidates(
                sub_dir, repo_root=repo_root, rel_dir=rel_dir, warnings=warnings
            )
        )
        candidates.extend(
            _discover_node_candidates(
                sub_dir, repo_root=repo_root, rel_dir=rel_dir, warnings=warnings
            )
        )
        if not root_is_cargo_workspace:
            sub_rust, _ = _discover_rust_candidates(
                sub_dir, repo_root=repo_root, rel_dir=rel_dir, warnings=warnings
            )
            candidates.extend(sub_rust)
        candidates.extend(_discover_go_candidates(sub_dir, repo_root=repo_root, rel_dir=rel_dir))

    deduped: list[DetectedVerifyCandidate] = []
    seen: set[tuple[str, str]] = set()
    for candidate in candidates:
        key = (candidate.command, candidate.source)
        if key not in seen:
            seen.add(key)
            deduped.append(candidate)

    if len(deduped) == 1:
        return deduped, [], deduped[0]
    if len(deduped) > 1:
        warnings.append(
            "Multiple verification candidates detected across languages, lockfiles, or "
            "subprojects; leaving recommended_verify unset instead of guessing."
        )
        return deduped, list(deduped), None
    return [], [], None


def _is_path_inside(target: Path, parent: Path) -> bool:
    try:
        resolved_target = target.resolve()
        resolved_parent = parent.resolve()
    except OSError:
        return False
    return resolved_target == resolved_parent or resolved_target.is_relative_to(resolved_parent)


def _extract_finder_mapping_paths(finder_file: Path) -> list[Path]:
    """Statically parse a PEP 660 editable finder module with `ast` to find mapped directories."""
    try:
        if not finder_file.is_file() or finder_file.stat().st_size > _MAX_STATIC_READ_BYTES:
            return []
        source = finder_file.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source, filename=str(finder_file))
    except (OSError, SyntaxError):
        return []

    paths: list[Path] = []
    for node in tree.body:
        target_names: list[str] = []
        value_node: ast.expr | None = None
        if isinstance(node, ast.Assign):
            target_names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value_node = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target_names = [node.target.id]
            value_node = node.value
        if value_node is None or not any(
            name in {"MAPPING", "NAMESPACES"} for name in target_names
        ):
            continue
        try:
            literal = ast.literal_eval(value_node)
        except (ValueError, SyntaxError):
            continue
        if isinstance(literal, dict):
            for val in literal.values():
                if isinstance(val, str) and val.strip():
                    paths.append(Path(val.strip()))
                elif isinstance(val, list):
                    for item in val:
                        if isinstance(item, str) and item.strip():
                            paths.append(Path(item.strip()))
    return paths


def _collect_site_packages_dirs(venv_dir: Path) -> list[Path]:
    """Locate deduplicated `site-packages` directories inside a virtual environment."""
    candidates: list[Path] = []
    for lib_name in ("lib", "lib64"):
        lib_dir = venv_dir / lib_name
        if not lib_dir.is_dir():
            continue
        try:
            for py_dir in sorted(lib_dir.iterdir(), key=lambda p: p.name):
                if py_dir.is_dir() and py_dir.name.startswith("python"):
                    sp = py_dir / "site-packages"
                    if sp.is_dir():
                        candidates.append(sp)
        except OSError:
            continue
    win_sp = venv_dir / "Lib" / "site-packages"
    if win_sp.is_dir():
        candidates.append(win_sp)

    deduped: list[Path] = []
    seen: set[Path] = set()
    for sp in candidates:
        try:
            resolved = sp.resolve()
        except OSError:
            continue
        if resolved not in seen:
            seen.add(resolved)
            deduped.append(resolved)
    return deduped


def _has_python_src_layout(base_dir: Path) -> bool:
    """Return True when `base_dir/src` is a Python `src/` package layout (not Rust/TS/etc.)."""
    src_dir = base_dir / "src"
    if not src_dir.is_dir() or src_dir.is_symlink():
        return False

    pyproject_text = _read_bounded_text(base_dir / "pyproject.toml", repo_root=base_dir)
    if pyproject_text is not None:
        try:
            parsed = tomllib.loads(pyproject_text)
        except tomllib.TOMLDecodeError:
            parsed = {}
        if _pyproject_uses_src_layout(parsed):
            return True

    try:
        for child in src_dir.iterdir():
            if child.name.startswith(".") or child.is_symlink():
                continue
            if child.is_file() and child.suffix == ".py":
                return True
            if child.is_dir():
                if (child / "__init__.py").is_file():
                    return True
                try:
                    if any(
                        sub.is_file() and not sub.is_symlink() and sub.suffix == ".py"
                        for sub in child.iterdir()
                    ):
                        return True
                except OSError:
                    continue
    except OSError:
        return False
    return False


def _target_shadows_worktree(
    target_path: Path,
    *,
    resolved_repo: Path,
    resolved_worktree: Path | None,
) -> bool:
    """Return True when an editable target points into `repo_root` outside `worktree_path`."""
    if resolved_worktree is not None and _is_path_inside(target_path, resolved_worktree):
        return False
    return _is_path_inside(target_path, resolved_repo)


def check_python_import_shadowing(
    repo_root: Path,
    worktree_path: Path | None = None,
    venv_path: Path | None = None,
) -> list[str]:
    """Detect Python `src/` layouts and `.venv` editable links pointing back to `repo_root`.

    Returns actionable warning messages whenever running verification from an isolated
    worktree could import stale main-repository code instead of worktree edits.
    """
    warnings: list[str] = []
    resolved_repo = repo_root.expanduser().resolve()
    resolved_worktree = worktree_path.expanduser().resolve() if worktree_path is not None else None

    if _has_python_src_layout(resolved_repo) or (
        resolved_worktree is not None and _has_python_src_layout(resolved_worktree)
    ):
        warnings.append(
            f"Detected Python `src/` layout at {resolved_repo / 'src'}: prepend "
            "`<worktree>/src` to PYTHONPATH (or use a worktree-local virtualenv) so "
            "verification does not import stale main-repo modules."
        )

    venv_candidates: list[Path] = []
    if venv_path is not None:
        venv_candidates.append(venv_path.expanduser())
    else:
        venv_candidates.append(resolved_repo / ".venv")
        if resolved_worktree is not None and resolved_worktree != resolved_repo:
            venv_candidates.append(resolved_worktree / ".venv")

    seen_venvs: set[Path] = set()
    reported_targets: set[tuple[str, str]] = set()
    for raw_venv in venv_candidates:
        if not raw_venv.is_dir():
            continue
        try:
            resolved_venv = raw_venv.resolve()
        except OSError:
            continue
        if resolved_venv in seen_venvs:
            continue
        seen_venvs.add(resolved_venv)

        for site_packages in _collect_site_packages_dirs(resolved_venv):
            # 1. Legacy *.egg-link editable installs
            for egg_link in sorted(site_packages.glob("*.egg-link"), key=lambda p: p.name):
                try:
                    lines = egg_link.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    continue
                first = next((ln.strip() for ln in lines if ln.strip()), "")
                if not first:
                    continue
                target = Path(first)
                if not target.is_absolute():
                    target = (site_packages / target).resolve()
                if _target_shadows_worktree(
                    target, resolved_repo=resolved_repo, resolved_worktree=resolved_worktree
                ):
                    key = (egg_link.name, str(target.resolve()))
                    if key not in reported_targets:
                        reported_targets.add(key)
                        warnings.append(
                            f"Editable `{egg_link.name}` in {resolved_venv} points to main repo "
                            f"path `{target.resolve()}`, which can shadow worktree imports and "
                            "produce false PASS verification results."
                        )

            # 2. *.pth direct paths and PEP 660 editable finder modules
            for pth_file in sorted(site_packages.glob("*.pth"), key=lambda p: p.name):
                try:
                    lines = pth_file.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    continue
                for raw_line in lines:
                    line = raw_line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if line.startswith(("import ", "import\t")):
                        match = _PTH_IMPORT_RE.match(line)
                        if match:
                            finder_mod = site_packages / f"{match.group(1)}.py"
                            for mapped in _extract_finder_mapping_paths(finder_mod):
                                if _target_shadows_worktree(
                                    mapped,
                                    resolved_repo=resolved_repo,
                                    resolved_worktree=resolved_worktree,
                                ):
                                    key = (pth_file.name, str(mapped.resolve()))
                                    if key not in reported_targets:
                                        reported_targets.add(key)
                                        warnings.append(
                                            f"Editable `.pth` `{pth_file.name}` in {resolved_venv} "
                                            f"maps imports to main repo path `{mapped.resolve()}`, "
                                            "which can shadow worktree imports and produce false "
                                            "PASS verification results."
                                        )
                        continue
                    target = Path(line)
                    if not target.is_absolute():
                        target = (site_packages / target).resolve()
                    if _target_shadows_worktree(
                        target, resolved_repo=resolved_repo, resolved_worktree=resolved_worktree
                    ):
                        key = (pth_file.name, str(target.resolve()))
                        if key not in reported_targets:
                            reported_targets.add(key)
                            warnings.append(
                                f"Editable `.pth` `{pth_file.name}` in {resolved_venv} points to "
                                f"main repo path `{target.resolve()}`, which can shadow worktree "
                                "imports and produce false PASS verification results."
                            )

            # 3. PEP 610 direct_url.json fallback for editable installs without standard .pth paths
            for dist_info in sorted(site_packages.glob("*.dist-info"), key=lambda p: p.name):
                direct_url_path = dist_info / "direct_url.json"
                if not direct_url_path.is_file():
                    continue
                try:
                    payload: Any = json.loads(
                        direct_url_path.read_text(encoding="utf-8", errors="replace")
                    )
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(payload, dict):
                    continue
                dir_info = payload.get("dir_info")
                if not isinstance(dir_info, dict) or not dir_info.get("editable"):
                    continue
                raw_url = payload.get("url")
                if not isinstance(raw_url, str) or not raw_url.startswith("file://"):
                    continue
                parsed_url = urlparse(raw_url)
                raw_url_path = unquote(parsed_url.path)
                if not raw_url_path:
                    continue
                url_path = Path(raw_url_path)
                if not url_path.is_absolute():
                    continue
                if not _target_shadows_worktree(
                    url_path, resolved_repo=resolved_repo, resolved_worktree=resolved_worktree
                ):
                    continue
                resolved_target_str = str(url_path.resolve())
                if any(
                    Path(seen_target) == url_path.resolve()
                    or Path(seen_target).is_relative_to(url_path.resolve())
                    for _, seen_target in reported_targets
                ):
                    continue
                key = (dist_info.name, resolved_target_str)
                if key not in reported_targets:
                    reported_targets.add(key)
                    warnings.append(
                        f"Editable distribution `{dist_info.name}` in {resolved_venv} points to "
                        f"main repo path `{resolved_target_str}`, which can shadow worktree "
                        "imports and produce false PASS verification results."
                    )

    return warnings


def _select_safe_default_runners(
    *,
    explicit_runner: str | None,
    explicit_review_runner: str | None,
    capabilities: dict[str, RunnerCapabilities],
    warnings: list[str],
) -> tuple[str | None, str | None]:
    """Select default coding/review runners without ever implicitly choosing `mock` or `agy`."""
    codex_caps = capabilities.get(RunnerKind.CODEX.value)
    agy_caps = capabilities.get(RunnerKind.ANTIGRAVITY.value)

    recommended_runner: str | None = explicit_runner
    if recommended_runner is None:
        if (
            codex_caps is not None
            and codex_caps.available
            and not codex_caps.requires_explicit_consent
        ):
            recommended_runner = RunnerKind.CODEX.value
        elif agy_caps is not None and agy_caps.available:
            warnings.append(
                "Antigravity (`agy`) is installed but requires explicit consent for "
                "non-interactive auto-approval; pass `--runner antigravity` or configure "
                "`runner: antigravity` explicitly."
            )

    recommended_review_runner: str | None = explicit_review_runner
    if (
        recommended_review_runner is None
        and codex_caps is not None
        and codex_caps.supports_readonly_review
        and not codex_caps.requires_explicit_consent
    ):
        recommended_review_runner = RunnerKind.CODEX.value

    return recommended_runner, recommended_review_runner


def detect_solo_environment(
    start_dir: Path,
    *,
    explicit_branch: str | None = None,
) -> DetectedSoloEnvironment:
    """Validate Git preconditions and inspect repository config, verify commands, and runners.

    Strictly read-only: disables Git hooks (`-c core.hooksPath=/dev/null`), passes
    `--no-optional-locks`, never mutates `.git` or working tree files, and never executes
    untrusted repository code.
    """
    warnings: list[str] = []
    resolved_start = start_dir.expanduser().resolve()

    # Probe real local runners (never probe/select `mock` implicitly).
    runner_capabilities: dict[str, RunnerCapabilities] = {
        RunnerKind.CODEX.value: probe_runner_capabilities(RunnerKind.CODEX),
        RunnerKind.ANTIGRAVITY.value: probe_runner_capabilities(RunnerKind.ANTIGRAVITY),
    }

    if not resolved_start.exists() or not resolved_start.is_dir():
        recommended_runner, recommended_review_runner = _select_safe_default_runners(
            explicit_runner=None,
            explicit_review_runner=None,
            capabilities=runner_capabilities,
            warnings=warnings,
        )
        return DetectedSoloEnvironment(
            precondition_error=f"Start path is not an existing directory: {resolved_start}",
            recommended_runner=recommended_runner,
            recommended_review_runner=recommended_review_runner,
            runner_capabilities=runner_capabilities,
            warnings=warnings,
        )

    git_bin = _resolve_executable("git")
    if git_bin is None:
        recommended_runner, recommended_review_runner = _select_safe_default_runners(
            explicit_runner=None,
            explicit_review_runner=None,
            capabilities=runner_capabilities,
            warnings=warnings,
        )
        return DetectedSoloEnvironment(
            precondition_error="Git binary not found in PATH.",
            recommended_runner=recommended_runner,
            recommended_review_runner=recommended_review_runner,
            runner_capabilities=runner_capabilities,
            warnings=warnings,
        )

    bare_res = _run_git_readonly(git_bin, ["rev-parse", "--is-bare-repository"], cwd=resolved_start)
    if bare_res.returncode != 0:
        recommended_runner, recommended_review_runner = _select_safe_default_runners(
            explicit_runner=None,
            explicit_review_runner=None,
            capabilities=runner_capabilities,
            warnings=warnings,
        )
        return DetectedSoloEnvironment(
            precondition_error=f"Not a Git repository: {resolved_start}",
            recommended_runner=recommended_runner,
            recommended_review_runner=recommended_review_runner,
            runner_capabilities=runner_capabilities,
            warnings=warnings,
        )

    common_dir_res = _run_git_readonly(
        git_bin,
        ["rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=resolved_start,
    )
    git_common_dir: Path | None = None
    if common_dir_res.returncode == 0 and common_dir_res.stdout.strip():
        git_common_dir = Path(common_dir_res.stdout.strip()).resolve()
    else:
        fallback_common = _run_git_readonly(
            git_bin, ["rev-parse", "--git-common-dir"], cwd=resolved_start
        )
        if fallback_common.returncode == 0 and fallback_common.stdout.strip():
            raw_common = Path(fallback_common.stdout.strip())
            git_common_dir = (
                raw_common.resolve()
                if raw_common.is_absolute()
                else (resolved_start / raw_common).resolve()
            )

    if bare_res.stdout.strip().lower() == "true":
        recommended_runner, recommended_review_runner = _select_safe_default_runners(
            explicit_runner=None,
            explicit_review_runner=None,
            capabilities=runner_capabilities,
            warnings=warnings,
        )
        return DetectedSoloEnvironment(
            git_common_dir=git_common_dir,
            precondition_error=(
                "Bare Git repository is not supported for solo mode "
                f"(working tree required): {resolved_start}"
            ),
            recommended_runner=recommended_runner,
            recommended_review_runner=recommended_review_runner,
            runner_capabilities=runner_capabilities,
            warnings=warnings,
        )

    worktree_res = _run_git_readonly(
        git_bin, ["rev-parse", "--is-inside-work-tree"], cwd=resolved_start
    )
    if worktree_res.returncode != 0 or worktree_res.stdout.strip().lower() != "true":
        recommended_runner, recommended_review_runner = _select_safe_default_runners(
            explicit_runner=None,
            explicit_review_runner=None,
            capabilities=runner_capabilities,
            warnings=warnings,
        )
        return DetectedSoloEnvironment(
            git_common_dir=git_common_dir,
            precondition_error=(
                f"Path is inside Git metadata rather than a working tree: {resolved_start}"
            ),
            recommended_runner=recommended_runner,
            recommended_review_runner=recommended_review_runner,
            runner_capabilities=runner_capabilities,
            warnings=warnings,
        )

    toplevel_res = _run_git_readonly(git_bin, ["rev-parse", "--show-toplevel"], cwd=resolved_start)
    if toplevel_res.returncode != 0 or not toplevel_res.stdout.strip():
        recommended_runner, recommended_review_runner = _select_safe_default_runners(
            explicit_runner=None,
            explicit_review_runner=None,
            capabilities=runner_capabilities,
            warnings=warnings,
        )
        return DetectedSoloEnvironment(
            git_common_dir=git_common_dir,
            precondition_error=f"Unable to resolve Git repository root from {resolved_start}.",
            recommended_runner=recommended_runner,
            recommended_review_runner=recommended_review_runner,
            runner_capabilities=runner_capabilities,
            warnings=warnings,
        )

    repo_root = Path(toplevel_res.stdout.strip()).resolve()

    # Check dirty working tree strictly read-only.
    status_res = _run_git_readonly(git_bin, ["status", "--porcelain"], cwd=repo_root)
    is_dirty = status_res.returncode == 0 and bool(status_res.stdout.strip())

    # Validate explicit_branch syntax if provided.
    precondition_error: str | None = None
    cleaned_explicit_branch: str | None = None
    if explicit_branch is not None and explicit_branch.strip():
        try:
            cleaned_explicit_branch = validate_git_branch_name(
                explicit_branch, field_name="explicit_branch"
            )
        except ValueError as exc:
            precondition_error = str(exc)

    # Resolve HEAD commit, branch, detached HEAD, and unborn repo preconditions.
    base_branch: str | None = None
    base_sha: str | None = None
    if precondition_error is None:
        sym_res = _run_git_readonly(
            git_bin, ["symbolic-ref", "--quiet", "--short", "HEAD"], cwd=repo_root
        )
        head_commit_res = _run_git_readonly(
            git_bin, ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], cwd=repo_root
        )
        has_head_commit = head_commit_res.returncode == 0 and bool(head_commit_res.stdout.strip())
        current_branch = sym_res.stdout.strip() if sym_res.returncode == 0 else None

        if not has_head_commit:
            # Unborn / 0-commit repo (or orphan branch with no commits yet).
            if cleaned_explicit_branch is not None:
                local_ref_res = _run_git_readonly(
                    git_bin,
                    [
                        "rev-parse",
                        "--verify",
                        "--quiet",
                        f"refs/heads/{cleaned_explicit_branch}^{{commit}}",
                    ],
                    cwd=repo_root,
                )
                if local_ref_res.returncode == 0 and local_ref_res.stdout.strip():
                    base_branch = cleaned_explicit_branch
                    base_sha = local_ref_res.stdout.strip()
                else:
                    base_branch = cleaned_explicit_branch
                    precondition_error = (
                        "Repository has an unborn HEAD (0 commits) and local branch "
                        f"`refs/heads/{cleaned_explicit_branch}` has no commits; "
                        "create an initial commit first."
                    )
            else:
                base_branch = current_branch
                precondition_error = (
                    "Repository has an unborn HEAD (0 commits); create an initial commit "
                    "before running solo mode."
                )
        elif current_branch is None:
            # Detached HEAD state: requires explicit local branch.
            if cleaned_explicit_branch is None:
                precondition_error = (
                    "Repository is in detached HEAD state; pass an explicit local branch "
                    "(e.g. `--branch <name>`) or check out a branch first."
                )
            else:
                local_ref_res = _run_git_readonly(
                    git_bin,
                    [
                        "rev-parse",
                        "--verify",
                        "--quiet",
                        f"refs/heads/{cleaned_explicit_branch}^{{commit}}",
                    ],
                    cwd=repo_root,
                )
                if local_ref_res.returncode == 0 and local_ref_res.stdout.strip():
                    base_branch = cleaned_explicit_branch
                    base_sha = local_ref_res.stdout.strip()
                else:
                    base_branch = cleaned_explicit_branch
                    precondition_error = (
                        f"Detached HEAD: local branch `refs/heads/{cleaned_explicit_branch}` "
                        "does not exist; solo mode pins base_sha strictly to a local branch."
                    )
        else:
            target_branch = cleaned_explicit_branch or current_branch
            local_ref_res = _run_git_readonly(
                git_bin,
                [
                    "rev-parse",
                    "--verify",
                    "--quiet",
                    f"refs/heads/{target_branch}^{{commit}}",
                ],
                cwd=repo_root,
            )
            if local_ref_res.returncode == 0 and local_ref_res.stdout.strip():
                base_branch = target_branch
                base_sha = local_ref_res.stdout.strip()
            else:
                base_branch = target_branch
                precondition_error = (
                    f"Local branch `refs/heads/{target_branch}` does not exist; "
                    "solo mode pins base_sha strictly to a local branch."
                )

    if is_dirty and precondition_error is None and base_branch and base_sha:
        warnings.append(
            f"Working tree has uncommitted changes; solo mode will branch from local "
            f"`refs/heads/{base_branch}` ({base_sha[:12]}) without including dirty edits."
        )

    # Inspect raw `.forgecruise/config.yaml` keys (never Pydantic defaults).
    (
        explicit_config_keys,
        explicit_runner,
        explicit_review_runner,
        explicit_verify_cmd,
        explicit_protected_paths,
    ) = _inspect_explicit_config(repo_root, warnings)

    # Probe `mock` ONLY if explicitly requested in `.forgecruise/config.yaml`.
    if RunnerKind.MOCK.value in {explicit_runner, explicit_review_runner}:
        runner_capabilities[RunnerKind.MOCK.value] = probe_runner_capabilities(RunnerKind.MOCK)

    recommended_runner, recommended_review_runner = _select_safe_default_runners(
        explicit_runner=explicit_runner,
        explicit_review_runner=explicit_review_runner,
        capabilities=runner_capabilities,
        warnings=warnings,
    )

    # Python import-origin shadowing precheck.
    python_import_warnings = check_python_import_shadowing(repo_root)
    if (
        git_common_dir is not None
        and git_common_dir.name == ".git"
        and git_common_dir.parent.resolve() != repo_root
    ):
        main_repo_root = git_common_dir.parent.resolve()
        for warning in check_python_import_shadowing(main_repo_root, worktree_path=repo_root):
            if warning not in python_import_warnings:
                python_import_warnings.append(warning)

    # Static read-only verification command discovery.
    verify_candidates, ambiguous_candidates, recommended_verify = _discover_verify_candidates(
        repo_root, warnings
    )
    if python_import_warnings:
        for candidate in verify_candidates:
            if "pytest" in candidate.command:
                for warning in python_import_warnings:
                    if warning not in candidate.warnings:
                        candidate.warnings.append(warning)
        if recommended_verify is not None and "pytest" in recommended_verify.command:
            for warning in python_import_warnings:
                if warning not in recommended_verify.warnings:
                    recommended_verify.warnings.append(warning)

    return DetectedSoloEnvironment(
        repo_root=repo_root,
        git_common_dir=git_common_dir,
        base_branch=base_branch,
        base_sha=base_sha,
        is_dirty=is_dirty,
        precondition_error=precondition_error,
        explicit_config_keys=explicit_config_keys,
        explicit_runner=explicit_runner,
        explicit_review_runner=explicit_review_runner,
        explicit_verify_cmd=explicit_verify_cmd,
        explicit_protected_paths=explicit_protected_paths,
        verify_candidates=verify_candidates,
        ambiguous_candidates=ambiguous_candidates,
        recommended_verify=recommended_verify,
        recommended_runner=recommended_runner,
        recommended_review_runner=recommended_review_runner,
        runner_capabilities=runner_capabilities,
        python_import_warnings=python_import_warnings,
        warnings=warnings,
    )


__all__ = [
    "HOST_TOOLCHAIN_ENV_EXCLUSIONS",
    "PROBE_TIMEOUT_SEC",
    "DetectedSoloEnvironment",
    "DetectedVerifyCandidate",
    "RunnerCapabilities",
    "build_probe_env",
    "check_python_import_shadowing",
    "clear_runner_capability_cache",
    "detect_solo_environment",
    "probe_runner_capabilities",
    "strip_host_toolchain_env",
]
