"""Environment, runner, host auth, and workspace config diagnostics (`forgecruise doctor`)."""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markup import escape as rich_escape
from rich.table import Table

from forgecruise import __version__
from forgecruise.ade.orca import OrcaCLIClient, OrcaCLIError, resolve_orca_cli_bin
from forgecruise.config import (
    ConfigError,
    HostKind,
    OrcaConfig,
    ProjectConfig,
    ResearchIsolationMode,
    RunnerKind,
    SandboxKind,
    SubmoduleMode,
    VerifyCacheMountScope,
    VerifyExecutorMode,
    WorkspaceContext,
    _clean_git_env,
    is_engine_version_compatible,
    resolve_research_docs_paths,
    resolve_workspace,
    validate_orca_surface_compatibility,
    validate_submodule_mirror_path,
    validate_worktree_root,
)
from forgecruise.detect import (
    RunnerCapabilities,
    _run_probe_command,
    build_probe_env,
    probe_runner_capabilities,
)
from forgecruise.engine._helpers import (
    RunnerStage,
    classify_runner_identity_relation,
    resolve_effective_runner_identity,
    resolve_stage_runner_config,
)
from forgecruise.factory import _default_headless_review_kind, build_verify_executor
from forgecruise.harness.diagnostics import collect_review_and_coverage_advisories
from forgecruise.hosts.github import GitHostError, GitHubAppTokenProvider, GitHubAppVerification
from forgecruise.models import MergeStrategy, ReviewFinding, RunRecord, RuntimeEvent
from forgecruise.projections import (
    _HARNESS_EVENT_TYPES,
    open_readonly_runtime_store,
    redact_text,
)
from forgecruise.research.adapters import (
    resolve_adapter_kind,
    validate_registered_backend_binding,
)
from forgecruise.research.models import ResearchContract
from forgecruise.research.process import ResearchBackendError
from forgecruise.specs import FilesystemSpecStore
from forgecruise.verify_executors import (
    DockerContainerInspectInfo,
    ReplayIsolationError,
    inspect_docker_container,
    inspect_docker_image_id,
    is_digest_pinned_image,
    probe_docker_daemon_version,
    resolve_cache_mount_host_dir,
    resolve_docker_bin,
    resolve_verified_docker_exec_workdir,
    validate_extra_ro_mount_host_path,
    validate_live_container_state,
    verify_container_mount_mapping,
)
from forgecruise.workspace import WorkspaceError


@dataclass(frozen=True)
class DoctorResult:
    """Structured diagnostic outcome returned by `run_doctor()`."""

    report: dict[str, Any]
    exit_code: int
    ctx: WorkspaceContext | None
    cfg: ProjectConfig | None
    verification: GitHubAppVerification | None


_MERGE_TREE_HELP_RE = re.compile(r"^\s*usage:\s*git\s+merge-tree\b", re.IGNORECASE | re.MULTILINE)
_MERGE_TREE_MERGE_BASE_OPT_RE = re.compile(
    r"^\s*(?:-[A-Za-z0-9],\s*)?--(?:\[no-\])?merge-base(?:\s|=|$)",
    re.MULTILINE,
)


def _resolve_existing_probe_dir(*candidates: Path | None) -> Path:
    """Return the first existing directory from `candidates`, falling back safely."""
    for candidate in candidates:
        if candidate is not None:
            with contextlib.suppress(OSError):
                if candidate.is_dir():
                    return candidate
    with contextlib.suppress(OSError):
        cwd = Path.cwd()
        if cwd.is_dir():
            return cwd
    return Path(tempfile.gettempdir())


def _parse_merge_tree_help_supports_merge_base(stdout: str, stderr: str) -> bool | None:
    """Inspect `git merge-tree -h` output for `--merge-base` support (`True`/`False`/`None`)."""
    combined = f"{stdout}\n{stderr}"
    if not _MERGE_TREE_HELP_RE.search(combined):
        return None
    return bool(_MERGE_TREE_MERGE_BASE_OPT_RE.search(combined))


def _probe_git_merge_tree_merge_base_support(git_bin: str, *, cwd: Path) -> bool | None:
    """Run read-only hook-disabled `git merge-tree -h` with `LC_ALL=C`."""
    res = _run_probe_command(
        [
            git_bin,
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "protocol.ext.allow=never",
            "merge-tree",
            "-h",
        ],
        cwd=cwd,
        env=build_probe_env(extra_env={"LC_ALL": "C"}),
    )
    if res.timed_out or res.returncode not in {0, 129}:
        return None
    return _parse_merge_tree_help_supports_merge_base(res.stdout, res.stderr)


def _configured_rebase_sources(cfg: ProjectConfig | None) -> list[str]:
    """Return config entries enabling `MergeStrategy.REBASE` (config-only, no spec scan)."""
    if cfg is None:
        return []
    sources: list[str] = []
    if cfg.default_merge_strategy == MergeStrategy.REBASE:
        sources.append("default_merge_strategy")
    if cfg.default_promotion_merge_strategy == MergeStrategy.REBASE:
        sources.append("default_promotion_merge_strategy")
    for rule in cfg.branch_policies:
        branches_desc = ", ".join(rule.branches)
        if rule.merge_strategy == MergeStrategy.REBASE and (
            rule.allowed_kinds is None or bool(rule.allowed_kinds)
        ):
            sources.append(f"branch_policies[{branches_desc}].merge_strategy")
        if rule.allow_promotion and rule.promotion_merge_strategy == MergeStrategy.REBASE:
            sources.append(f"branch_policies[{branches_desc}].promotion_merge_strategy")
    return sources


def _format_git_rebase_support_status(
    supported: bool | None,
    *,
    git_available: bool,
    rebase_sources: Sequence[str],
) -> str:
    """Format Rich-escaped `Git Rebase Support` cell for `render_doctor_table`."""
    per_spec_note = "per-Spec merge_strategy: rebase overrides are enforced at replay time"
    if not git_available:
        return rich_escape(f"SKIP (Git CLI unavailable; {per_spec_note})")
    if supported is True:
        if rebase_sources:
            return rich_escape("OK (git merge-tree --merge-base supported)")
        return rich_escape(
            f"OK (git merge-tree --merge-base supported; rebase not configured; {per_spec_note})"
        )
    if supported is False:
        if rebase_sources:
            sources_desc = ", ".join(rebase_sources)
            return rich_escape(
                "FAIL (git merge-tree lacks --merge-base; rebase configured in "
                f"{sources_desc} — upgrade to Git 2.40+ or switch to 'squash'/'merge')"
            )
        return rich_escape(
            "WARN (git merge-tree lacks --merge-base; upgrade to Git 2.40+ for rebase; "
            f"{per_spec_note})"
        )
    if rebase_sources:
        sources_desc = ", ".join(rebase_sources)
        return rich_escape(
            "WARN (unable to verify git merge-tree --merge-base; rebase configured in "
            f"{sources_desc} — Git 2.40+ required; {per_spec_note})"
        )
    return rich_escape(f"WARN (unable to verify git merge-tree --merge-base; {per_spec_note})")


def _runner_binary_ok(
    kind: RunnerKind | None,
    *,
    agy_bin: str | None,
    codex_bin: str | None,
    codex_caps: RunnerCapabilities | None = None,
    agy_caps: RunnerCapabilities | None = None,
    for_review: bool = False,
) -> bool:
    if kind == RunnerKind.ANTIGRAVITY:
        if agy_bin is None:
            return False
        if agy_caps is not None and agy_caps.binary is not None:
            return agy_caps.supports_readonly_review if for_review else agy_caps.available
        return True
    if kind == RunnerKind.CODEX:
        if codex_bin is None:
            return False
        if codex_caps is not None and codex_caps.binary is not None:
            return codex_caps.supports_readonly_review if for_review else codex_caps.available
        return True
    return True


def _serialize_runner_capabilities(caps: RunnerCapabilities) -> dict[str, Any]:
    """Serialize `RunnerCapabilities` for JSON output with secret redaction."""
    data = caps.model_dump(mode="json")
    if isinstance(data.get("binary"), str):
        data["binary"] = redact_text(data["binary"])
    if isinstance(data.get("version"), str):
        data["version"] = redact_text(data["version"])
    if isinstance(data.get("error"), str):
        data["error"] = redact_text(data["error"])
    return data


def _sanitize_runner_display_text(raw: str) -> str:
    """Redact secrets and replace nonprintable/control characters inline for Rich table cells."""
    redacted = redact_text(raw)
    return "".join(ch if ch.isprintable() else "?" for ch in redacted)


def _format_runner_capability_status(
    caps: dict[str, Any] | None,
    *,
    binary_found: bool,
) -> str:
    """Format a Rich-escaped single-line capability summary for `render_doctor_table`."""
    raw_binary = caps.get("binary") if isinstance(caps, dict) else None
    binary_str = raw_binary if isinstance(raw_binary, str) else ""
    if not isinstance(caps, dict) or not binary_str.strip():
        return "Found (unverified)" if binary_found else "Optional (not found)"

    available = bool(caps.get("available"))
    readonly = bool(caps.get("supports_readonly_review"))
    requires_consent = bool(caps.get("requires_explicit_consent"))
    binary = _sanitize_runner_display_text(binary_str)
    version = _sanitize_runner_display_text(str(caps.get("version") or "").strip())
    error = _sanitize_runner_display_text(str(caps.get("error") or "").strip())

    details: list[str] = []
    if version:
        details.append(version)
    details.append(f"binary={binary}")
    details.append(f"coding={'ready' if available else 'unavailable'}")
    details.append(f"review={'ready' if readonly else 'unavailable'}")
    if requires_consent:
        details.append("explicit-consent")
    if error:
        details.append(error)

    if available and readonly:
        prefix = "Available"
    elif available or readonly:
        prefix = "Partial"
    else:
        prefix = "Unavailable"
    return rich_escape(f"{prefix} ({'; '.join(details)})")


def _extract_installed_orca_agents(payload: Any) -> list[str] | None:
    """Extract installed agent IDs from `orca agent installed --json`, or None if unavailable."""
    if not isinstance(payload, dict):
        return None
    raw_result = payload.get("result")
    inner: dict[str, Any] = raw_result if isinstance(raw_result, dict) else payload
    raw_agents = inner.get("agents")
    if not isinstance(raw_agents, list):
        return None
    installed: list[str] = []
    for entry in raw_agents:
        if isinstance(entry, str):
            cleaned = entry.strip()
            if cleaned:
                installed.append(cleaned)
        elif isinstance(entry, dict):
            if entry.get("installed") is False:
                continue
            raw_id = entry.get("id") or entry.get("agent") or entry.get("name")
            if isinstance(raw_id, str) and raw_id.strip():
                installed.append(raw_id.strip())
    return installed


def _validate_orca_stage_model_effort(cfg: ProjectConfig) -> str | None:
    """Validate Orca `--effort requires --model` strictly for stages routed to `RunnerKind.ORCA`."""
    invalid_stages: list[str] = []
    if cfg.runner == RunnerKind.ORCA:
        kind, model, effort, _source = resolve_stage_runner_config(
            cfg, "coding", execution_stage="dispatch"
        )
        if kind == RunnerKind.ORCA and effort is not None and model is None:
            invalid_stages.append(
                f"coding (effort={effort.value}, model=None; set `coding_model` or "
                "clear `coding_effort: null` in `.forgecruise/local.yaml`)"
            )
    if (cfg.converge_runner or cfg.runner) == RunnerKind.ORCA:
        kind, model, effort, _source = resolve_stage_runner_config(
            cfg, "converge", execution_stage="converge"
        )
        if (
            kind == RunnerKind.ORCA
            and effort is not None
            and model is None
            and (cfg.converge_runner == RunnerKind.ORCA or cfg.converge_effort is not None)
        ):
            invalid_stages.append(
                f"converge (effort={effort.value}, model=None; set `converge_model` "
                "(or `coding_model`) or clear `converge_effort: null` in "
                "`.forgecruise/local.yaml`)"
            )
    if not invalid_stages:
        return None
    return (
        "Orca CLI requires `--model` whenever `--effort` is set (`--effort requires --model`) "
        f"for stage(s): {'; '.join(invalid_stages)}"
    )


def _evaluate_council_readiness(
    cfg: ProjectConfig | None,
    *,
    agy_bin: str | None,
    codex_bin: str | None,
    codex_caps: RunnerCapabilities,
    agy_caps: RunnerCapabilities,
) -> tuple[bool, dict[str, Any] | None]:
    """Evaluate local Council readiness using probed read-only capabilities (zero network)."""
    if cfg is None:
        return True, None
    policy = cfg.review_policy.council
    converge_kind, *_ = resolve_stage_runner_config(cfg, "review", execution_stage="converge")

    ready_by_kind: dict[str, bool] = {}
    err_by_kind: dict[str, str | None] = {}
    for kind_val, binary, caps, label in (
        (RunnerKind.CODEX.value, codex_bin, codex_caps, "Codex"),
        (RunnerKind.ANTIGRAVITY.value, agy_bin, agy_caps, "Antigravity"),
    ):
        if binary is None:
            ready_by_kind[kind_val] = False
            err_by_kind[kind_val] = redact_text(caps.error or f"{label} binary not found in PATH")
        elif caps.binary is not None:
            ok = bool(caps.supports_readonly_review and caps.review_flags)
            ready_by_kind[kind_val] = ok
            err_by_kind[kind_val] = (
                None if ok else redact_text(caps.error or f"{label} read-only review unavailable")
            )
        else:
            ready_by_kind[kind_val], err_by_kind[kind_val] = True, None
    ready_headless = [k for k, is_ok in ready_by_kind.items() if is_ok]

    def _result(
        ok: bool,
        status: str,
        *,
        applicable: bool = True,
        degraded: bool = False,
        members: list[dict[str, Any]] | None = None,
        warning: str | None = None,
        error: str | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        return ok, {
            "applicable": applicable,
            "mode": policy.mode,
            "seats": policy.seats,
            "unavailable_seat_policy": policy.unavailable_seat_policy,
            "auto_detect_peer_runner": policy.auto_detect_peer_runner,
            "status": status,
            "ready": ok,
            "degraded": degraded,
            "ready_headless_runners": ready_headless,
            "members": members or [],
            "warning": warning,
            "error": error,
        }

    if (
        policy.mode == "off"
        or (not policy.on_protected_branches and not policy.on_promotion)
        or (policy.mode == "auto" and not policy.members and converge_kind == RunnerKind.MOCK)
    ):
        return _result(True, "inapplicable", applicable=False)

    if not policy.members and converge_kind == RunnerKind.MOCK:
        return _result(
            True,
            "ready",
            members=[
                {
                    "runner": RunnerKind.MOCK.value,
                    "model": None,
                    "effort": None,
                    "ready": True,
                    "error": None,
                }
            ],
        )

    specs = (
        [(m.runner.value, m.model, m.effort.value if m.effort else None) for m in policy.members]
        if policy.members
        else [(converge_kind.value, None, None)]
    )
    members = [
        {
            "runner": r,
            "model": m,
            "effort": e,
            "ready": ready_by_kind.get(r, False),
            "error": None if ready_by_kind.get(r, False) else err_by_kind.get(r),
        }
        for r, m, e in specs
    ]
    missing = list(dict.fromkeys(r for r, _, _ in specs if not ready_by_kind.get(r, False)))
    if not missing:
        return _result(True, "ready", members=members)

    configured = {r for r, _, _ in specs} | ({converge_kind.value} if policy.members else set())
    if policy.unavailable_seat_policy == "peer_runner":
        peers = [
            RunnerKind.ANTIGRAVITY.value if m == RunnerKind.CODEX.value else RunnerKind.CODEX.value
            for m in missing
        ]
        if all(
            ready_by_kind.get(p, False) and (p in configured or policy.auto_detect_peer_runner)
            for p in peers
        ):
            return _result(
                True,
                "degraded",
                degraded=True,
                members=members,
                warning=(
                    f"Council runner(s) unavailable ({', '.join(missing)}); "
                    f"unavailable_seat_policy=peer_runner can fill seats via "
                    f"{', '.join(dict.fromkeys(peers))}."
                ),
            )

    return _result(
        False,
        "unavailable",
        members=members,
        error=(
            f"Council runner(s) unavailable ({', '.join(missing)}) under "
            f"unavailable_seat_policy={policy.unavailable_seat_policy!r}."
        ),
    )


def _evaluate_docker_exec_readiness(
    ctx: WorkspaceContext | None,
    cfg: ProjectConfig,
    *,
    orca_worktree_root_note: str | None,
) -> tuple[bool, dict[str, Any]]:
    """Run strictly read-only bounded readiness diagnostics for `docker_exec`."""
    ve = cfg.verify_executor
    errors: list[str] = []
    warnings: list[str] = []
    trust_boundary_note = (
        "Trusted-container boundary: `docker_exec` shares the existing dev container's "
        "trust domain (no ephemeral container isolation) and unconditionally disables "
        "verification evidence reuse."
    )
    warnings.append(trust_boundary_note)

    configured_docker_bin = ve.docker_bin or "docker"
    resolved_docker_bin = resolve_docker_bin(ve.docker_bin)
    docker_available = resolved_docker_bin is not None
    daemon_reachable = False
    docker_server_version: str | None = None
    daemon_error: str | None = None

    container_name = ve.container or ""
    container_exists = False
    container_running = False
    container_status: str | None = None
    container_id: str | None = None
    container_error: str | None = None
    container_info: DockerContainerInspectInfo | None = None

    if not docker_available:
        daemon_error = f"Docker executable not found: {configured_docker_bin}"
        errors.append(daemon_error)
    else:
        assert resolved_docker_bin is not None
        server_ver, ver_err = probe_docker_daemon_version(resolved_docker_bin)
        if server_ver is not None:
            daemon_reachable = True
            docker_server_version = redact_text(server_ver)
        else:
            daemon_error = redact_text(ver_err or "Docker daemon unreachable")
            errors.append(f"Docker daemon unreachable: {daemon_error}")

        if daemon_reachable:
            info, inspect_err, _cancelled = inspect_docker_container(
                resolved_docker_bin, container_name
            )
            if info is not None:
                container_info = info
                container_exists = True
                container_status = info.status
                container_id = info.container_id
                state_err = validate_live_container_state(info)
                if state_err is None:
                    container_running = True
                else:
                    container_error = redact_text(state_err)
                    errors.append(container_error)
            else:
                container_error = redact_text(
                    inspect_err or f"Docker container {container_name!r} not found"
                )
                errors.append(f"Docker container {container_name!r} unavailable: {container_error}")

    worktree_root_ok = True
    worktree_root_exists: bool | None = None
    worktree_root_error: str | None = None
    if cfg.worktree_root:
        try:
            normalized_wt = validate_worktree_root(
                cfg.worktree_root, key_name="worktree_root", err_cls=ConfigError
            )
            wt_path = Path(normalized_wt)
            worktree_root_exists = wt_path.exists()
            if not worktree_root_exists:
                worktree_root_ok = False
                worktree_root_error = f"Configured worktree_root does not exist: {normalized_wt}"
                errors.append(worktree_root_error)
            elif not wt_path.is_dir():
                worktree_root_ok = False
                worktree_root_error = (
                    f"Configured worktree_root is not a directory: {normalized_wt}"
                )
                errors.append(worktree_root_error)
        except ConfigError as exc:
            worktree_root_ok = False
            worktree_root_error = redact_text(str(exc))
            errors.append(worktree_root_error)

    mount_mappings_ok = container_info is not None
    mount_mapping_checks: list[dict[str, Any]] = []
    if container_info is not None:
        for mapping in ve.mount_mappings:
            try:
                resolved_host, canonical_container = verify_container_mount_mapping(
                    mapping, container_info=container_info
                )
                mount_mapping_checks.append(
                    {
                        "host_prefix": mapping.host_prefix,
                        "resolved_host_prefix": str(resolved_host),
                        "container_prefix": canonical_container,
                        "ok": True,
                        "error": None,
                    }
                )
            except (WorkspaceError, ConfigError, ValueError) as exc:
                err_msg = redact_text(str(exc))
                mount_mappings_ok = False
                errors.append(err_msg)
                mount_mapping_checks.append(
                    {
                        "host_prefix": mapping.host_prefix,
                        "resolved_host_prefix": None,
                        "container_prefix": mapping.container_prefix,
                        "ok": False,
                        "error": err_msg,
                    }
                )
    else:
        for mapping in ve.mount_mappings:
            mount_mapping_checks.append(
                {
                    "host_prefix": mapping.host_prefix,
                    "resolved_host_prefix": None,
                    "container_prefix": mapping.container_prefix,
                    "ok": False,
                    "error": "Skipped (container unavailable)",
                }
            )

    verify_scratch_root_str: str | None = (
        str(ctx.resolved_verify_scratch_root) if ctx is not None else None
    )
    verify_scratch_root_mapped: bool = False
    verify_scratch_root_container_path: str | None = None
    verify_scratch_root_error: str | None = None

    worktrees_dir_str: str | None = str(ctx.worktrees_dir) if ctx is not None else None
    worktrees_dir_mapped: bool | None = None
    worktrees_dir_container_path: str | None = None
    worktrees_dir_error: str | None = None

    if ctx is not None and container_info is not None:
        try:
            _, mapped_scratch, _ = resolve_verified_docker_exec_workdir(
                ctx.resolved_verify_scratch_root,
                mount_mappings=ve.mount_mappings,
                container_info=container_info,
                must_exist=False,
            )
            verify_scratch_root_mapped = True
            verify_scratch_root_container_path = mapped_scratch
        except (WorkspaceError, ConfigError, ValueError) as exc:
            verify_scratch_root_mapped = False
            base_err = redact_text(str(exc))
            if "worktree_root" not in base_err:
                base_err = (
                    f"{base_err} (hint: set `worktree_root` in `.forgecruise/local.yaml` "
                    "inside a verified writable `mount_mappings` `host_prefix`)."
                )
            verify_scratch_root_error = base_err
            errors.append(f"verify_scratch_root mapping check failed: {base_err}")

        if cfg.sandbox == SandboxKind.GIT:
            try:
                _, mapped_wt_dir, _ = resolve_verified_docker_exec_workdir(
                    ctx.worktrees_dir,
                    mount_mappings=ve.mount_mappings,
                    container_info=container_info,
                    must_exist=False,
                )
                worktrees_dir_mapped = True
                worktrees_dir_container_path = mapped_wt_dir
            except (WorkspaceError, ConfigError, ValueError) as exc:
                worktrees_dir_mapped = False
                base_err = redact_text(str(exc))
                if "worktree_root" not in base_err:
                    base_err = (
                        f"{base_err} (hint: set `worktree_root` in `.forgecruise/local.yaml` "
                        "inside a verified writable `mount_mappings` `host_prefix`)."
                    )
                worktrees_dir_error = base_err
                errors.append(f"worktrees_dir mapping check failed: {base_err}")
    elif ctx is None:
        verify_scratch_root_mapped = True

    ok = (
        docker_available
        and daemon_reachable
        and container_exists
        and container_running
        and worktree_root_ok
        and mount_mappings_ok
        and verify_scratch_root_mapped
        and (worktrees_dir_mapped is not False)
        and not errors
    )
    return ok, {
        "mode": VerifyExecutorMode.DOCKER_EXEC.value,
        "ok": ok,
        "ready": ok,
        "docker_checked": True,
        "docker_bin": resolved_docker_bin or configured_docker_bin,
        "docker_available": docker_available,
        "daemon_reachable": daemon_reachable,
        "docker_server_version": docker_server_version,
        "daemon_error": daemon_error,
        "container": container_name,
        "container_exists": container_exists,
        "container_running": container_running,
        "container_status": container_status,
        "container_id": container_id,
        "container_error": container_error,
        "mount_mappings_ok": mount_mappings_ok,
        "mount_mappings": mount_mapping_checks,
        "verify_scratch_root": verify_scratch_root_str,
        "verify_scratch_root_mapped": verify_scratch_root_mapped,
        "verify_scratch_root_container_path": verify_scratch_root_container_path,
        "verify_scratch_root_error": verify_scratch_root_error,
        "worktrees_dir": worktrees_dir_str,
        "worktrees_dir_mapped": worktrees_dir_mapped,
        "worktrees_dir_container_path": worktrees_dir_container_path,
        "worktrees_dir_error": worktrees_dir_error,
        "worktree_root": cfg.worktree_root,
        "worktree_root_exists": worktree_root_exists,
        "worktree_root_ok": worktree_root_ok,
        "worktree_root_error": worktree_root_error,
        "orca_worktree_root_note": orca_worktree_root_note,
        "trust_boundary_note": trust_boundary_note,
        "reuse_disabled": True,
        "warnings": warnings,
        "errors": errors,
    }


def _evaluate_verify_executor_readiness(
    ctx: WorkspaceContext | None,
    cfg: ProjectConfig | None,
) -> tuple[bool, dict[str, Any] | None]:
    """Run read-only readiness diagnostics for `verify_executor` (zero-overhead in `host` mode)."""
    if cfg is None:
        return True, None

    ve = cfg.verify_executor
    orca_worktree_root_note: str | None = (
        "Orca owns task worktrees; `worktree_root` governs verification checkouts."
        if (cfg.sandbox == SandboxKind.ORCA and cfg.worktree_root)
        else None
    )

    if ve.mode == VerifyExecutorMode.HOST:
        return True, {
            "mode": VerifyExecutorMode.HOST.value,
            "ok": True,
            "ready": True,
            "docker_checked": False,
            "worktree_root": cfg.worktree_root,
            "worktree_root_ok": True,
            "orca_worktree_root_note": orca_worktree_root_note,
            "warnings": [],
            "errors": [],
        }

    if ve.mode == VerifyExecutorMode.DOCKER_EXEC:
        return _evaluate_docker_exec_readiness(
            ctx,
            cfg,
            orca_worktree_root_note=orca_worktree_root_note,
        )

    # mode == docker_run: strictly read-only bounded checks (never pull images or mutate state)
    errors: list[str] = []
    warnings: list[str] = []

    configured_docker_bin = ve.docker_bin or "docker"
    resolved_docker_bin = resolve_docker_bin(ve.docker_bin)
    docker_available = resolved_docker_bin is not None
    daemon_reachable = False
    docker_server_version: str | None = None
    daemon_error: str | None = None

    image = ve.image or ""
    image_digest_pinned = is_digest_pinned_image(image)
    image_pin_status = "digest-pinned" if image_digest_pinned else "floating"
    image_present = False
    image_id: str | None = None
    image_error: str | None = None

    if not docker_available:
        daemon_error = f"Docker executable not found: {configured_docker_bin}"
        errors.append(daemon_error)
    else:
        assert resolved_docker_bin is not None
        server_ver, ver_err = probe_docker_daemon_version(resolved_docker_bin)
        if server_ver is not None:
            daemon_reachable = True
            docker_server_version = redact_text(server_ver)
        else:
            daemon_error = redact_text(ver_err or "Docker daemon unreachable")
            errors.append(f"Docker daemon unreachable: {daemon_error}")

        if daemon_reachable:
            resolved_id, inspect_err, _cancelled = inspect_docker_image_id(
                resolved_docker_bin, image
            )
            if resolved_id is not None:
                image_present = True
                image_id = resolved_id
            else:
                image_error = redact_text(
                    inspect_err or f"Docker image {image!r} is not present locally"
                )
                errors.append(
                    f"Docker image {image!r} not found locally (doctor never pulls images): "
                    f"{image_error}"
                )

    if not image_digest_pinned:
        warnings.append(
            f"Docker image {image!r} uses a floating tag (not `@sha256:` pinned); "
            "cross-host verification evidence reuse is disabled."
        )

    worktree_root_ok = True
    worktree_root_exists: bool | None = None
    worktree_root_error: str | None = None
    if cfg.worktree_root:
        try:
            normalized_wt = validate_worktree_root(
                cfg.worktree_root, key_name="worktree_root", err_cls=ConfigError
            )
            wt_path = Path(normalized_wt)
            worktree_root_exists = wt_path.exists()
            if not worktree_root_exists:
                worktree_root_ok = False
                worktree_root_error = f"Configured worktree_root does not exist: {normalized_wt}"
                errors.append(worktree_root_error)
            elif not wt_path.is_dir():
                worktree_root_ok = False
                worktree_root_error = (
                    f"Configured worktree_root is not a directory: {normalized_wt}"
                )
                errors.append(worktree_root_error)
        except ConfigError as exc:
            worktree_root_ok = False
            worktree_root_error = redact_text(str(exc))
            errors.append(worktree_root_error)

    extra_ro_mounts_ok = True
    extra_ro_mount_checks: list[dict[str, Any]] = []
    for ro in ve.extra_ro_mounts:
        try:
            resolved_ro = validate_extra_ro_mount_host_path(ro, workdir=ve.workdir)
            extra_ro_mount_checks.append(
                {
                    "host_path": ro.host_path,
                    "resolved_path": str(resolved_ro),
                    "container_path": ro.container_path,
                    "ok": True,
                    "error": None,
                }
            )
        except (WorkspaceError, ConfigError, ValueError) as exc:
            err_msg = redact_text(str(exc))
            extra_ro_mounts_ok = False
            errors.append(err_msg)
            extra_ro_mount_checks.append(
                {
                    "host_path": ro.host_path,
                    "resolved_path": None,
                    "container_path": ro.container_path,
                    "ok": False,
                    "error": err_msg,
                }
            )

    cache_mounts_ok = True
    cache_mount_checks: list[dict[str, Any]] = []
    for cm in ve.cache_mounts:
        try:
            host_cache = resolve_cache_mount_host_dir(
                cm,
                verify_cache_dir=cfg.verify_cache_dir,
                state_dir=ctx.state_dir if ctx is not None else None,
                workdir=ve.workdir,
                create=False,
                slot_id=0 if cm.scope == VerifyCacheMountScope.PER_SLOT else None,
                project_id=ctx.project_id if ctx is not None else None,
            )
            cache_mount_checks.append(
                {
                    "name": cm.name,
                    "scope": cm.scope.value,
                    "target": cm.target,
                    "host_path": str(host_cache),
                    "exists": host_cache.exists(),
                    "ok": True,
                    "error": None,
                }
            )
        except (WorkspaceError, ConfigError, ValueError) as exc:
            err_msg = redact_text(str(exc))
            cache_mounts_ok = False
            errors.append(err_msg)
            cache_mount_checks.append(
                {
                    "name": cm.name,
                    "scope": cm.scope.value,
                    "target": cm.target,
                    "host_path": None,
                    "exists": False,
                    "ok": False,
                    "error": err_msg,
                }
            )

    ok = (
        docker_available
        and daemon_reachable
        and image_present
        and worktree_root_ok
        and extra_ro_mounts_ok
        and cache_mounts_ok
        and not errors
    )
    return ok, {
        "mode": VerifyExecutorMode.DOCKER_RUN.value,
        "ok": ok,
        "ready": ok,
        "docker_checked": True,
        "docker_bin": resolved_docker_bin or configured_docker_bin,
        "docker_available": docker_available,
        "daemon_reachable": daemon_reachable,
        "docker_server_version": docker_server_version,
        "daemon_error": daemon_error,
        "image": image,
        "image_present": image_present,
        "image_id": image_id,
        "image_digest_pinned": image_digest_pinned,
        "image_pin_status": image_pin_status,
        "image_error": image_error,
        "network": ve.network,
        "read_only_rootfs": ve.read_only_rootfs,
        "workdir": ve.workdir,
        "worktree_root": cfg.worktree_root,
        "worktree_root_exists": worktree_root_exists,
        "worktree_root_ok": worktree_root_ok,
        "worktree_root_error": worktree_root_error,
        "orca_worktree_root_note": orca_worktree_root_note,
        "extra_ro_mounts_ok": extra_ro_mounts_ok,
        "extra_ro_mounts": extra_ro_mount_checks,
        "cache_mounts_ok": cache_mounts_ok,
        "cache_mounts": cache_mount_checks,
        "warnings": warnings,
        "errors": errors,
    }


def _evaluate_submodule_readiness(
    cfg: ProjectConfig | None,
    *,
    git_bin: str | None,
) -> tuple[bool, dict[str, Any] | None]:
    """Validate configured `submodule_mirrors` (zero overhead when `submodules == 'none'`)."""
    if cfg is None:
        return True, None
    mode = cfg.submodules
    if mode == SubmoduleMode.NONE:
        return True, {
            "mode": SubmoduleMode.NONE.value,
            "ok": True,
            "ready": True,
            "checked": False,
            "mirrors": [],
            "errors": [],
        }

    errors: list[str] = []
    mirror_checks: list[dict[str, Any]] = []
    for rel_path, raw_mirror in sorted(cfg.submodule_mirrors.items()):
        exists = False
        is_git_repo = False
        entry_ok = False
        entry_error: str | None = None
        try:
            normalized = validate_submodule_mirror_path(
                raw_mirror,
                key_name=f"submodule_mirrors[{rel_path!r}]",
                err_cls=ConfigError,
            )
            mirror_path = Path(normalized)
            exists = mirror_path.exists()
            if not exists:
                entry_error = (
                    f"Configured submodule mirror for {rel_path!r} does not exist: {normalized}"
                )
            elif not mirror_path.is_dir():
                entry_error = (
                    f"Configured submodule mirror for {rel_path!r} is not a directory: {normalized}"
                )
            elif not git_bin:
                entry_error = (
                    f"Git CLI unavailable to validate submodule mirror for {rel_path!r}: "
                    f"{normalized}"
                )
            else:
                mirror_real = mirror_path.resolve(strict=True)
                if str(mirror_real) != normalized:
                    entry_error = (
                        f"Configured submodule mirror for {rel_path!r} resolved through a "
                        f"symlink ({normalized} -> {mirror_real})"
                    )
                else:
                    proc = subprocess.run(
                        [
                            git_bin,
                            "-c",
                            "core.hooksPath=/dev/null",
                            "-c",
                            "core.fsmonitor=false",
                            "-c",
                            "protocol.ext.allow=never",
                            "rev-parse",
                            "--git-dir",
                        ],
                        cwd=mirror_real,
                        env=_clean_git_env(),
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=10,
                    )
                    raw_git_dir = proc.stdout.strip()
                    if proc.returncode != 0 or not raw_git_dir:
                        detail = redact_text(
                            proc.stderr.strip() or raw_git_dir or f"exit {proc.returncode}"
                        )
                        entry_error = (
                            f"Configured submodule mirror for {rel_path!r} is not a valid Git "
                            f"repository ({normalized}): {detail}"
                        )
                    else:
                        resolved_git_dir = (mirror_real / raw_git_dir).resolve()
                        if resolved_git_dir not in {
                            mirror_real,
                            (mirror_real / ".git").resolve(),
                        }:
                            entry_error = (
                                f"Configured submodule mirror for {rel_path!r} is not a Git "
                                f"repository root ({normalized})"
                            )
                        else:
                            is_git_repo = True
                            entry_ok = True
        except (ConfigError, OSError, subprocess.SubprocessError) as exc:
            entry_error = redact_text(str(exc))

        if entry_error is not None:
            errors.append(entry_error)
        mirror_checks.append(
            {
                "path": rel_path,
                "mirror_path": raw_mirror,
                "exists": exists,
                "is_git_repo": is_git_repo,
                "ok": entry_ok,
                "error": entry_error,
            }
        )

    ok = not errors
    return ok, {
        "mode": mode.value,
        "ok": ok,
        "ready": ok,
        "checked": True,
        "mirrors": mirror_checks,
        "errors": errors,
    }


def _check_non_world_writable_path(path: Path, *, label: str) -> str | None:
    """Return an error string if `path` (or non-sticky parent dir) is world-writable."""
    try:
        st = os.stat(path)
    except OSError as exc:
        return f"Unable to inspect {label} ({path}): {exc}"
    if st.st_mode & stat.S_IWOTH:
        return f"Insecure world-writable {label} (mode={oct(st.st_mode & 0o777)}): {path}"
    try:
        parent_st = os.stat(path.parent)
    except OSError:
        return None
    if (parent_st.st_mode & stat.S_IWOTH) and not (parent_st.st_mode & stat.S_ISVTX):
        return f"Insecure non-sticky world-writable parent directory for {label}: {path.parent}"
    return None


def _evaluate_research_readiness(
    ctx: WorkspaceContext | None,
    cfg: ProjectConfig | None,
) -> tuple[bool, dict[str, Any] | None]:
    """Validate opt-in research backend bindings & external docs root (zero overhead when off)."""
    if cfg is None:
        return True, None
    rp = cfg.research_policy
    if not rp.enabled:
        return True, {
            "enabled": False,
            "ok": True,
            "ready": True,
            "checked": False,
            "docs_paths": None,
            "backends": [],
            "warnings": [],
            "errors": [],
        }

    errors: list[str] = []
    warnings: list[str] = []

    if rp.max_budget is None:
        errors.append(
            "research_policy.max_budget must be configured when research_policy.enabled is true."
        )

    # 1. Validate external experiments_docs_root & docs subdirectories via config.py resolver.
    docs_report: dict[str, Any] | None = None
    docs_ok = True
    if ctx is not None:
        try:
            docs = resolve_research_docs_paths(ctx, cfg)
            docs_err: str | None = None
            if not docs.root.exists():
                docs_ok = False
                docs_err = f"Research docs root does not exist: {docs.root}"
            elif not docs.root.is_dir():
                docs_ok = False
                docs_err = f"Research docs root is not a directory: {docs.root}"
            elif not os.access(docs.root, os.R_OK | os.W_OK | os.X_OK):
                docs_ok = False
                docs_err = f"Research docs root is not readable/writable: {docs.root}"
            else:
                perm_err = _check_non_world_writable_path(docs.root, label="research docs root")
                if perm_err is not None:
                    docs_ok = False
                    docs_err = perm_err
                else:
                    for sub_label, sub_dir in (
                        ("experiments_docs_subdir", docs.experiments_dir),
                        ("adr_docs_subdir", docs.adr_dir),
                    ):
                        if sub_dir.exists():
                            if not sub_dir.is_dir():
                                docs_ok = False
                                docs_err = f"Research {sub_label} is not a directory: {sub_dir}"
                                break
                            if not os.access(sub_dir, os.R_OK | os.W_OK | os.X_OK):
                                docs_ok = False
                                docs_err = f"Research {sub_label} is not accessible: {sub_dir}"
                                break
                            sub_perm_err = _check_non_world_writable_path(
                                sub_dir, label=f"research {sub_label}"
                            )
                            if sub_perm_err is not None:
                                docs_ok = False
                                docs_err = sub_perm_err
                                break
            if docs_err is not None:
                errors.append(redact_text(docs_err))
            docs_report = {
                "root": str(docs.root),
                "experiments_dir": str(docs.experiments_dir),
                "adr_dir": str(docs.adr_dir),
                "ok": docs_ok,
                "error": redact_text(docs_err) if docs_err else None,
            }
        except ConfigError as exc:
            docs_ok = False
            msg = redact_text(str(exc))
            errors.append(msg)
            docs_report = {
                "root": rp.experiments_docs_root,
                "experiments_dir": None,
                "adr_dir": None,
                "ok": False,
                "error": msg,
            }

    # Collect active research specs once (read-only) for policy_sha drift checks.
    active_spec_policy_shas: dict[str, list[tuple[str, str]]] = {}
    if ctx is not None and (ctx.specs_root / "active").is_dir():
        try:
            spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
            for spec in spec_store.list_specs(include_archived=False):
                if isinstance(spec.research, ResearchContract):
                    active_spec_policy_shas.setdefault(spec.research.backend, []).append(
                        (spec.id, spec.research.policy_sha)
                    )
        except (OSError, ValueError) as exc:
            errors.append(f"Cannot validate active research Specs: {redact_text(str(exc))}")

    # Construct verify_executor once for paired replay isolation checks (fail closed on error).
    verify_exec = None
    verify_exec_error: str | None = None
    if ctx is not None:
        try:
            verify_exec = build_verify_executor(ctx)
        except ConfigError as exc:
            verify_exec_error = redact_text(str(exc))

    # Lazy Docker daemon check (probed at most once if any isolated_container binding exists).
    docker_probed = False
    docker_bin: str | None = None
    docker_daemon_ok = False
    docker_daemon_err: str | None = None

    def _ensure_docker_probed() -> None:
        nonlocal docker_probed, docker_bin, docker_daemon_ok, docker_daemon_err
        if docker_probed:
            return
        docker_probed = True
        docker_bin = resolve_docker_bin(cfg.verify_executor.docker_bin)
        if docker_bin is None:
            docker_daemon_ok = False
            docker_daemon_err = (
                f"Docker executable not found: {cfg.verify_executor.docker_bin or 'docker'}"
            )
            return
        ver, ver_err = probe_docker_daemon_version(docker_bin)
        if ver is not None:
            docker_daemon_ok = True
        else:
            docker_daemon_ok = False
            docker_daemon_err = redact_text(ver_err or "Docker daemon unreachable")

    backend_names = sorted(
        set(rp.allowed_backends) | set(rp.backend_bindings) | set(active_spec_policy_shas)
    )
    if not backend_names:
        warnings.append(
            "research_policy.enabled is true but no backends are listed in allowed_backends."
        )

    backend_checks: list[dict[str, Any]] = []
    for name in backend_names:
        allowed = name in rp.allowed_backends
        binding = rp.backend_bindings.get(name)
        b_errors: list[str] = []
        b_warnings: list[str] = []
        adapter_kind: str | None = None
        computed_policy_sha: str | None = None
        isolation_mode: str | None = binding.isolation_mode.value if binding is not None else None
        pin_ok = False
        permissions_ok = True
        isolation_ok = False
        policy_digest_ok = False
        replay_isolation_ok = True

        required_by = active_spec_policy_shas.get(name, [])
        if required_by and not allowed:
            for spec_id, _ in required_by:
                b_errors.append(
                    f"Active Spec {spec_id} requires backend {name!r} absent from allowed_backends."
                )
        elif not allowed:
            b_warnings.append(
                f"Backend {name!r} has a local.yaml binding but is not in allowed_backends."
            )
        if binding is None:
            b_errors.append(
                f"Research backend {name!r} has no machine-local binding in "
                "local.yaml research_policy.backend_bindings."
            )
        else:
            try:
                adapter_kind = resolve_adapter_kind(name, binding)
            except ResearchBackendError as exc:
                b_errors.append(redact_text(str(exc)))

            # Validate isolation capability match, preset pins, policy_sha, and paired replay.
            if allowed:
                try:
                    adapter_kind, _b, computed_policy_sha = validate_registered_backend_binding(
                        backend_name=name,
                        policy=rp,
                        verify_executor=verify_exec,
                        expected_policy_sha=None,
                    )
                    isolation_ok = True
                    policy_digest_ok = True
                except ReplayIsolationError as exc:
                    isolation_ok = True
                    replay_isolation_ok = False
                    b_errors.append(redact_text(str(exc)))
                    with contextlib.suppress(Exception):
                        _, _, computed_policy_sha = validate_registered_backend_binding(
                            backend_name=name,
                            policy=rp,
                            verify_executor=None,
                            expected_policy_sha=None,
                        )
                        policy_digest_ok = True
                except ResearchBackendError as exc:
                    b_errors.append(redact_text(str(exc)))

                # Fail closed if paired replay VerifyExecutor failed to construct for Type B/C.
                if ctx is not None and verify_exec is None and adapter_kind != "discovery":
                    replay_isolation_ok = False
                    b_errors.append(
                        f"Paired replay VerifyExecutor unavailable for {name!r}: "
                        f"{verify_exec_error or 'unconfigured'}"
                    )

            # Check active research specs referencing this backend for policy_sha drift.
            if computed_policy_sha is not None and name in active_spec_policy_shas:
                for spec_id, spec_policy_sha in active_spec_policy_shas[name]:
                    if spec_policy_sha != computed_policy_sha:
                        policy_digest_ok = False
                        b_errors.append(
                            f"Active Spec {spec_id} pins policy_sha={spec_policy_sha[:12]}... "
                            f"which does not match computed {computed_policy_sha[:12]}... "
                            f"for backend {name!r}."
                        )

            # Validate binary or digest-pinned container image & non-world-writable permissions.
            if binding.isolation_mode == ResearchIsolationMode.TRUSTED_LOCAL:
                if not binding.executable:
                    b_errors.append(
                        f"trusted_local backend {name!r} requires an absolute 'executable'."
                    )
                else:
                    exe_path = Path(binding.executable)
                    if not exe_path.is_file() or not os.access(exe_path, os.X_OK):
                        b_errors.append(
                            f"Backend {name!r} executable missing or not executable: {exe_path}"
                        )
                    else:
                        perm_err = _check_non_world_writable_path(
                            exe_path, label=f"backend {name!r} executable"
                        )
                        if perm_err is not None:
                            permissions_ok = False
                            b_errors.append(redact_text(perm_err))
                        else:
                            pin_ok = True
            elif binding.isolation_mode == ResearchIsolationMode.ISOLATED_CONTAINER:
                image = binding.image_digest or ""
                if not is_digest_pinned_image(image):
                    b_errors.append(
                        f"isolated_container backend {name!r} requires '@sha256:' digest-pinned "
                        f"image_digest, got {image!r}."
                    )
                else:
                    _ensure_docker_probed()
                    if not docker_daemon_ok or docker_bin is None:
                        b_errors.append(
                            f"Docker unavailable to verify backend {name!r} image {image!r}: "
                            f"{docker_daemon_err}"
                        )
                    else:
                        image_id, inspect_err, _cancelled = inspect_docker_image_id(
                            docker_bin, image
                        )
                        if image_id is not None:
                            pin_ok = True
                        else:
                            b_errors.append(
                                f"Pinned research image {image!r} for {name!r} not found locally "
                                f"(doctor never pulls): {redact_text(inspect_err or 'missing')}"
                            )
                for ro_entry in binding.read_only_mounts:
                    host_str = ro_entry.split(":", 1)[0]
                    host_p = Path(host_str)
                    if host_p.is_symlink() or not host_p.exists():
                        b_errors.append(
                            f"Backend {name!r} read_only_mount missing or symlinked: {host_str}"
                        )
                    else:
                        ro_perm_err = _check_non_world_writable_path(
                            host_p, label=f"backend {name!r} read_only_mount"
                        )
                        if ro_perm_err is not None:
                            permissions_ok = False
                            b_errors.append(redact_text(ro_perm_err))

        entry_ok = not b_errors or not (allowed or required_by)
        if not entry_ok:
            errors.extend(b_errors)
        warnings.extend(b_warnings)
        backend_checks.append(
            {
                "name": name,
                "allowed": allowed,
                "bound": binding is not None,
                "adapter_kind": adapter_kind,
                "isolation_mode": isolation_mode,
                "pin_ok": pin_ok,
                "isolation_ok": isolation_ok,
                "replay_isolation_ok": replay_isolation_ok,
                "policy_digest_ok": policy_digest_ok,
                "policy_sha": computed_policy_sha,
                "permissions_ok": permissions_ok,
                "ok": entry_ok,
                "warnings": b_warnings,
                "errors": b_errors,
            }
        )

    ok = docs_ok and not errors
    return ok, {
        "enabled": True,
        "ok": ok,
        "ready": ok,
        "checked": True,
        "require_isolated_for_untrusted": rp.require_isolated_for_untrusted,
        "docs_paths": docs_report,
        "backends": backend_checks,
        "warnings": warnings,
        "errors": errors,
    }


def _effective_runners_summary(cfg: ProjectConfig) -> dict[str, dict[str, str | None]]:
    """Compute effective `(runner, model, effort, identity_certainty, source)` across 4 stages."""
    summary: dict[str, dict[str, str | None]] = {}
    stages: tuple[tuple[RunnerStage, str], ...] = (
        ("coding", "dispatch"),
        ("review", "dispatch"),
        ("converge", "converge"),
        ("skeptic_verifier", "dispatch"),
    )
    for stage, exec_stage in stages:
        kind, model, effort, source = resolve_stage_runner_config(
            cfg,
            stage,
            execution_stage=exec_stage,
        )
        summary[stage] = {
            "runner": kind.value,
            "model": model,
            "effort": effort.value if effort else None,
            "identity_certainty": "known" if model is not None else "unknown",
            "source": source,
        }
    return summary


def run_doctor(
    path: Path | None = None,
    *,
    project: str | None = None,
    repo: Path | None = None,
    verify_bot: bool = False,
    token_provider_cls: type[Any] | None = None,
    orca_client_cls: type[Any] | None = None,
) -> DoctorResult:
    """Verify Python, Git, runners (incl. converge & verifier), Orca, host auth, and config."""
    git_bin = shutil.which("git")
    gh_bin = shutil.which("gh")
    codex_bin = shutil.which("codex")
    agy_bin = shutil.which("agy")
    openssl_bin = shutil.which("openssl")

    codex_caps = probe_runner_capabilities(
        RunnerKind.CODEX,
        binary=codex_bin,
        bypass_cache=True,
    )
    agy_caps = probe_runner_capabilities(
        RunnerKind.ANTIGRAVITY,
        binary=agy_bin,
        bypass_cache=True,
    )
    effective_codex_bin = codex_bin or codex_caps.binary
    effective_agy_bin = agy_bin or agy_caps.binary
    runner_capabilities = {
        RunnerKind.CODEX.value: _serialize_runner_capabilities(codex_caps),
        RunnerKind.ANTIGRAVITY.value: _serialize_runner_capabilities(agy_caps),
    }

    provider_cls = token_provider_cls or GitHubAppTokenProvider
    orca_cls = orca_client_cls or OrcaCLIClient

    config_ok = False
    config_error = ""
    ctx: WorkspaceContext | None = None
    cfg: ProjectConfig | None = None
    try:
        ctx = resolve_workspace(
            path or Path("."),
            project=project,
            repo_override=repo,
            explicit_path=(path is not None),
        )
        cfg = ctx.config
        validate_orca_surface_compatibility(cfg, source="effective configuration")
        config_ok = True
    except ConfigError as exc:
        config_error = redact_text(str(exc))

    engine_version_ok = True
    min_engine_version: str | None = None
    if ctx is not None and ctx.workspace_config and ctx.workspace_config.min_engine_version:
        min_engine_version = ctx.workspace_config.min_engine_version
        engine_version_ok = is_engine_version_compatible(__version__, min_engine_version)

    git_ok = False
    git_repo_ok = False
    managed_repo_synced: bool | None = None
    git_merge_tree_merge_base_supported: bool | None = None
    target_check_dir = ctx.target_repo if ctx is not None else (path or Path(".")).resolve()
    if git_bin:
        ver_proc = subprocess.run([git_bin, "--version"], capture_output=True, text=True)
        git_ok = ver_proc.returncode == 0
        if git_ok:
            probe_cwd = _resolve_existing_probe_dir(
                target_check_dir,
                ctx.workspace_root if ctx is not None else None,
                (path or Path(".")).resolve(),
            )
            git_merge_tree_merge_base_supported = _probe_git_merge_tree_merge_base_support(
                git_bin, cwd=probe_cwd
            )

        if ctx is not None and ctx.is_managed_checkout:
            if (target_check_dir / ".git").exists():
                rev_proc = subprocess.run(
                    [
                        git_bin,
                        "-c",
                        "core.hooksPath=/dev/null",
                        "rev-parse",
                        "--is-inside-work-tree",
                    ],
                    cwd=target_check_dir,
                    capture_output=True,
                    text=True,
                )
                git_repo_ok = rev_proc.returncode == 0
                managed_repo_synced = git_repo_ok
            else:
                managed_repo_synced = False
                git_repo_ok = True
        elif target_check_dir.is_dir():
            rev_proc = subprocess.run(
                [git_bin, "-c", "core.hooksPath=/dev/null", "rev-parse", "--is-inside-work-tree"],
                cwd=target_check_dir,
                capture_output=True,
                text=True,
            )
            git_repo_ok = rev_proc.returncode == 0

    py_ok = sys.version_info >= (3, 12)
    github_app_configured = bool(cfg and cfg.github_app is not None)
    github_app_key_ok = True
    github_app_key_source: str | None = None
    if cfg and cfg.github_app is not None:
        github_app_key_ok, github_app_key_source = cfg.github_app.key_source_status()

    openssl_ok = (openssl_bin is not None) if github_app_configured else True

    effective_runners = _effective_runners_summary(cfg) if cfg is not None else None
    coding_review_relation: str | None = None
    review_skeptic_relation: str | None = None
    advisories: list[dict[str, Any]] = []
    historical_tier1_coverage: float | None = None

    if cfg is not None:
        coding_id = resolve_effective_runner_identity(cfg, "coding")
        review_id = resolve_effective_runner_identity(cfg, "review")
        skeptic_id = resolve_effective_runner_identity(cfg, "skeptic_verifier")
        coding_review_relation = classify_runner_identity_relation(coding_id, review_id)
        review_skeptic_relation = classify_runner_identity_relation(review_id, skeptic_id)

        ro_runs: list[RunRecord] = []
        ro_findings: list[ReviewFinding] = []
        ro_events: list[RuntimeEvent] = []
        if ctx is not None:
            store_res = open_readonly_runtime_store(ctx.runtime_db)
            if store_res.store is not None:
                try:
                    ro_runs = store_res.store.list_runs()
                    ro_findings = store_res.store.list_all_findings()
                    ro_events = store_res.store.list_events_by_types(_HARNESS_EVENT_TYPES)
                except (sqlite3.Error, ValueError, TypeError, IndexError, KeyError):
                    ro_runs, ro_findings, ro_events = [], [], []
                finally:
                    with contextlib.suppress(Exception):
                        store_res.store.close()

        raw_advisories, historical_tier1_coverage = collect_review_and_coverage_advisories(
            runs=ro_runs,
            findings=ro_findings,
            events=ro_events,
            coding_identity=coding_id,
            review_identity=review_id,
            cli_project_flag=ctx.cli_project_flag if ctx is not None else "",
        )
        advisories = [
            {
                "code": adv.code,
                "category": adv.category,
                "severity": adv.severity.value,
                "title": redact_text(adv.title),
                "evidence": redact_text(adv.evidence),
                "action_hint": redact_text(adv.action_hint),
                "cli_command": adv.cli_command,
            }
            for adv in raw_advisories
        ]

    runner_bin_ok = _runner_binary_ok(
        cfg.runner if cfg else None,
        agy_bin=effective_agy_bin,
        codex_bin=effective_codex_bin,
        codex_caps=codex_caps,
        agy_caps=agy_caps,
        for_review=False,
    )
    resolved_review_kind = (
        (
            cfg.review_runner
            or (_default_headless_review_kind(cfg) if cfg.runner == RunnerKind.ORCA else cfg.runner)
        )
        if cfg
        else None
    )
    review_runner_bin_ok = _runner_binary_ok(
        resolved_review_kind,
        agy_bin=effective_agy_bin,
        codex_bin=effective_codex_bin,
        codex_caps=codex_caps,
        agy_caps=agy_caps,
        for_review=True,
    )
    converge_runner_bin_ok = _runner_binary_ok(
        cfg.converge_runner if cfg else None,
        agy_bin=effective_agy_bin,
        codex_bin=effective_codex_bin,
        codex_caps=codex_caps,
        agy_caps=agy_caps,
        for_review=False,
    )
    skeptic_verifier_runner_bin_ok = _runner_binary_ok(
        cfg.review_policy.skeptic_verifier_runner if cfg else None,
        agy_bin=effective_agy_bin,
        codex_bin=effective_codex_bin,
        codex_caps=codex_caps,
        agy_caps=agy_caps,
        for_review=True,
    )
    council_ok, council_readiness = _evaluate_council_readiness(
        cfg,
        agy_bin=effective_agy_bin,
        codex_bin=effective_codex_bin,
        codex_caps=codex_caps,
        agy_caps=agy_caps,
    )

    orca_required = bool(
        cfg
        and (
            cfg.sandbox == SandboxKind.ORCA
            or cfg.runner == RunnerKind.ORCA
            or cfg.review_runner == RunnerKind.ORCA
            or cfg.converge_runner == RunnerKind.ORCA
        )
    )
    orca_cli_bin: str | None = None
    orca_available: bool | None = None
    orca_status_ok: bool | None = None
    orca_status_payload: dict[str, Any] | None = None
    orca_error: str | None = None
    orca_config_ok = True
    orca_ok = True
    if orca_required and cfg is not None:
        orca_cfg = cfg.orca or OrcaConfig()
        try:
            orca_cli_bin = resolve_orca_cli_bin(orca_cfg.cli_bin)
            resolved_path = shutil.which(orca_cli_bin) or (
                orca_cli_bin if Path(orca_cli_bin).is_file() else None
            )
            orca_available = resolved_path is not None
            if not orca_available:
                orca_status_ok = False
                orca_error = f"Orca CLI binary not found: {orca_cli_bin}"
                if sys.platform.lower().startswith("linux") and (
                    orca_cli_bin == "orca-ide" or Path(orca_cli_bin).name == "orca-ide"
                ):
                    orca_error += (
                        " (hint: ensure `~/.config/orca/linux-orca-cli-shim/orca-ide` is on PATH "
                        "or set `orca.cli_bin` in `.forgecruise/local.yaml`)"
                    )
            else:
                client = orca_cls(
                    cli_bin=orca_cli_bin,
                    environment=orca_cfg.environment,
                    max_retries=0,
                )
                status_payload = client.status()
                orca_status_payload = status_payload
                raw_result = status_payload.get("result")
                inner: dict[str, Any] = (
                    raw_result if isinstance(raw_result, dict) else status_payload
                )
                raw_app_info = inner.get("app")
                app_info = raw_app_info if isinstance(raw_app_info, dict) else None
                raw_runtime_info = inner.get("runtime")
                runtime_info = raw_runtime_info if isinstance(raw_runtime_info, dict) else None
                if app_info is not None and app_info.get("running") is False:
                    orca_status_ok = False
                    orca_error = "Orca runtime reports app.running=false"
                elif runtime_info is not None and runtime_info.get("reachable") is False:
                    orca_status_ok = False
                    orca_error = "Orca runtime reports runtime.reachable=false"
                elif (
                    runtime_info is not None
                    and runtime_info.get("state") is not None
                    and str(runtime_info.get("state")).strip().lower() not in {"ready", "connected"}
                ):
                    orca_status_ok = False
                    orca_error = (
                        f"Orca runtime reports runtime.state={runtime_info.get('state')!r} "
                        "(expected 'ready' or 'connected')"
                    )
                else:
                    orca_status_ok = True

                if orca_status_ok and (
                    cfg.runner == RunnerKind.ORCA or cfg.converge_runner == RunnerKind.ORCA
                ):
                    installed_payload: Any = None
                    if hasattr(client, "agent_installed"):
                        with contextlib.suppress(Exception):
                            installed_payload = client.agent_installed()
                    installed_agents = _extract_installed_orca_agents(installed_payload)
                    if installed_agents is not None:
                        expected_agent = orca_cfg.coding_agent.strip().lower()
                        if expected_agent not in {agent.lower() for agent in installed_agents}:
                            orca_status_ok = False
                            installed_desc = (
                                ", ".join(installed_agents) if installed_agents else "none"
                            )
                            orca_error = (
                                f"Configured orca.coding_agent={orca_cfg.coding_agent!r} is not "
                                f"installed in Orca (installed: {installed_desc})"
                            )
        except OrcaCLIError as exc:
            if orca_available is None:
                orca_available = False
            orca_status_ok = False
            orca_error = redact_text(str(exc))

        orca_stage_config_error = _validate_orca_stage_model_effort(cfg)
        if orca_stage_config_error is not None:
            orca_config_ok = False
            if orca_error is None:
                orca_error = orca_stage_config_error

        orca_ok = bool(orca_available and orca_status_ok and orca_config_ok)

    host_bin_ok = True
    if cfg and cfg.host == HostKind.GITHUB:
        host_bin_ok = gh_bin is not None

    host_auth_configured = bool(cfg and cfg.host_auth is not None)
    host_auth_provider: str | None = cfg.host_auth.provider if (cfg and cfg.host_auth) else None
    host_auth_flavor: str | None = cfg.host_auth.flavor if (cfg and cfg.host_auth) else None
    host_auth_token_ok = True
    host_auth_token_source: str | None = None
    host_auth_human_token_ok = False
    host_auth_human_token_source: str | None = None
    host_auth_error: str | None = None
    host_auth_ok = True
    if cfg and cfg.host_auth is not None:
        host_auth_token_ok, host_auth_token_source = cfg.host_auth.token_source_status()
        host_auth_human_token_ok, host_auth_human_token_source = (
            cfg.host_auth.human_token_source_status()
        )

    if cfg and cfg.host in {HostKind.GITLAB, HostKind.BITBUCKET}:
        if cfg.host_auth is None:
            host_auth_ok = False
            host_auth_token_ok = False
            host_auth_token_source = "unconfigured"
            host_auth_error = f"`host_auth` must be configured when host={cfg.host.value!r}"
        elif cfg.host_auth.provider != cfg.host.value:
            host_auth_ok = False
            host_auth_error = (
                f"`host_auth.provider` ({cfg.host_auth.provider!r}) does not match "
                f"`host` ({cfg.host.value!r})"
            )
        elif not host_auth_token_ok:
            host_auth_ok = False
            host_auth_error = f"Bot token unavailable ({host_auth_token_source})"
        elif (
            cfg.host == HostKind.BITBUCKET
            and cfg.host_auth.flavor == "server"
            and not cfg.host_auth.api_base_url
            and not cfg.repo_url
        ):
            host_auth_ok = False
            host_auth_error = "Bitbucket Server requires `host_auth.api_base_url` or `repo_url`"

    github_app_verified: bool | None = None
    github_app_verify_error: str | None = None
    verification: GitHubAppVerification | None = None
    if verify_bot:
        if cfg is None or cfg.github_app is None:
            github_app_verified = False
            github_app_verify_error = "No `github_app` section configured"
        elif not github_app_key_ok:
            github_app_verified = False
            github_app_verify_error = (
                f"GitHub App private key unavailable ({github_app_key_source})"
            )
        elif not openssl_ok:
            github_app_verified = False
            github_app_verify_error = "openssl CLI not found in PATH"
        else:
            try:
                verification = provider_cls(cfg.github_app).verify_installation()
                github_app_verified = True
            except GitHostError as exc:
                github_app_verified = False
                github_app_verify_error = redact_text(str(exc))

    verify_executor_ok, verify_executor_report = _evaluate_verify_executor_readiness(ctx, cfg)
    submodules_ok, submodules_report = _evaluate_submodule_readiness(cfg, git_bin=git_bin)
    research_ok, research_report = _evaluate_research_readiness(ctx, cfg)
    rebase_configured = bool(_configured_rebase_sources(cfg))
    git_rebase_ok = not (rebase_configured and git_merge_tree_merge_base_supported is False)

    healthy = (
        py_ok
        and git_ok
        and git_repo_ok
        and git_rebase_ok
        and config_ok
        and engine_version_ok
        and runner_bin_ok
        and review_runner_bin_ok
        and converge_runner_bin_ok
        and skeptic_verifier_runner_bin_ok
        and council_ok
        and orca_ok
        and verify_executor_ok
        and submodules_ok
        and research_ok
        and host_bin_ok
        and host_auth_ok
        and github_app_key_ok
        and openssl_ok
        and (github_app_verified is not False)
    )
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    report: dict[str, Any] = {
        "ok": healthy,
        "version": __version__,
        "min_engine_version": min_engine_version,
        "engine_version_ok": engine_version_ok,
        "workspace_mode": ctx.mode.value if ctx else None,
        "project_id": ctx.project_id if ctx else None,
        "target_repo": str(ctx.target_repo) if ctx else None,
        "is_managed_checkout": ctx.is_managed_checkout if ctx else None,
        "managed_repo_synced": managed_repo_synced,
        "python_version": py_ver,
        "python_ok": py_ok,
        "git_available": git_ok,
        "git_worktree_ok": git_repo_ok,
        "git_merge_tree_merge_base_supported": git_merge_tree_merge_base_supported,
        "gh_available": gh_bin is not None,
        "openssl_available": openssl_bin is not None,
        "codex_available": effective_codex_bin is not None,
        "antigravity_available": effective_agy_bin is not None,
        "runner_capabilities": runner_capabilities,
        "orca_required": orca_required,
        "orca_cli_bin": orca_cli_bin,
        "orca_available": orca_available,
        "orca_status_ok": orca_status_ok,
        "orca_status": orca_status_payload,
        "orca_error": orca_error,
        "github_app_configured": github_app_configured,
        "github_app_key_ok": github_app_key_ok,
        "github_app_key_source": github_app_key_source,
        "github_app_verified": github_app_verified,
        "github_app_repositories": verification.repositories if verification else None,
        "github_app_permissions": verification.permissions if verification else None,
        "github_app_verify_error": github_app_verify_error,
        "host_auth_configured": host_auth_configured,
        "host_auth_provider": host_auth_provider,
        "host_auth_flavor": host_auth_flavor,
        "host_auth_token_ok": host_auth_token_ok,
        "host_auth_token_source": host_auth_token_source,
        "host_auth_human_token_ok": host_auth_human_token_ok,
        "host_auth_human_token_source": host_auth_human_token_source,
        "host_auth_error": host_auth_error,
        "config_valid": config_ok,
        "config_error": config_error or None,
        "sandbox": cfg.sandbox.value if cfg else None,
        "runner": cfg.runner.value if cfg else None,
        "review_runner": cfg.review_runner.value if (cfg and cfg.review_runner) else None,
        "converge_runner": cfg.converge_runner.value if (cfg and cfg.converge_runner) else None,
        "skeptic_verifier_runner": (
            cfg.review_policy.skeptic_verifier_runner.value
            if (cfg and cfg.review_policy.skeptic_verifier_runner)
            else None
        ),
        "review_runner_bin_ok": review_runner_bin_ok,
        "converge_runner_bin_ok": converge_runner_bin_ok,
        "skeptic_verifier_runner_bin_ok": skeptic_verifier_runner_bin_ok,
        "council_ok": council_ok,
        "council_readiness": council_readiness,
        "verify_executor_ok": verify_executor_ok,
        "verify_executor": verify_executor_report,
        "submodules_ok": submodules_ok,
        "submodules": submodules_report,
        "research_ok": research_ok,
        "research": research_report,
        "effective_runners": effective_runners,
        "coding_review_relation": coding_review_relation,
        "review_skeptic_relation": review_skeptic_relation,
        "historical_tier1_coverage": historical_tier1_coverage,
        "advisories": advisories,
        "host": cfg.host.value if cfg else None,
    }

    if healthy:
        exit_code = 0
    elif not config_ok or not git_ok:
        exit_code = 2
    else:
        exit_code = 1

    return DoctorResult(
        report=report,
        exit_code=exit_code,
        ctx=ctx,
        cfg=cfg,
        verification=verification,
    )


def render_doctor_table(
    result: DoctorResult,
    console: Console,
    *,
    verify_bot: bool = False,
) -> None:
    """Render doctor diagnostics into a Rich table with full markup escaping."""
    rep = result.report
    ctx = result.ctx
    cfg = result.cfg
    verification = result.verification

    table = Table(title="ForgeCruise Environment Doctor")
    table.add_column("Check", style="bold")
    table.add_column("Status")
    table.add_row("Python >= 3.12", "OK" if rep["python_ok"] else "FAIL")
    if ctx is not None:
        mode_label = (
            f"{ctx.mode.value} (project={ctx.project_id})" if ctx.project_id else ctx.mode.value
        )
        table.add_row("Workspace Mode", rich_escape(mode_label))
        table.add_row("Target Repository", rich_escape(str(ctx.target_repo)))
    if rep["min_engine_version"]:
        ver_status = (
            f"OK ({rep['version']} >= {rep['min_engine_version']})"
            if rep["engine_version_ok"]
            else f"FAIL ({rep['version']} < {rep['min_engine_version']})"
        )
        table.add_row("Engine Version", rich_escape(ver_status))
    if rep["managed_repo_synced"] is False and ctx is not None and ctx.project_id:
        sync_hint = f"forgecruise project sync {shlex.quote(ctx.project_id)}"
        table.add_row("Git CLI & Target Repo", f"OK (pending sync: {rich_escape(sync_hint)})")
    else:
        git_ok = bool(rep["git_available"] and rep["git_worktree_ok"])
        table.add_row("Git CLI & Worktree", "OK" if git_ok else "FAIL")
    table.add_row(
        "Git Rebase Support",
        _format_git_rebase_support_status(
            rep.get("git_merge_tree_merge_base_supported"),
            git_available=bool(rep["git_available"]),
            rebase_sources=_configured_rebase_sources(cfg),
        ),
    )
    table.add_row(
        "Configuration",
        "OK" if rep["config_valid"] else rich_escape(str(rep["config_error"] or "invalid")),
    )
    table.add_row(
        "GitHub CLI (gh)",
        "Available" if rep["gh_available"] else "Optional (not found)",
    )
    table.add_row(
        "OpenSSL CLI (openssl)",
        "Available"
        if rep["openssl_available"]
        else ("FAIL (required for GitHub App)" if rep["github_app_configured"] else "Optional"),
    )
    runner_caps = rep.get("runner_capabilities")
    caps_map = runner_caps if isinstance(runner_caps, dict) else {}
    table.add_row(
        "Antigravity CLI (agy)",
        _format_runner_capability_status(
            caps_map.get(RunnerKind.ANTIGRAVITY.value),
            binary_found=bool(rep["antigravity_available"]),
        ),
    )
    table.add_row(
        "Codex CLI (codex)",
        _format_runner_capability_status(
            caps_map.get(RunnerKind.CODEX.value),
            binary_found=bool(rep["codex_available"]),
        ),
    )
    effective_runners = rep.get("effective_runners")
    if isinstance(effective_runners, dict):
        for stage_label, stage_key in (
            ("Coding Runner", "coding"),
            ("Review Runner", "review"),
            ("Converge Runner", "converge"),
            ("Skeptic Verifier", "skeptic_verifier"),
        ):
            stage_info = effective_runners.get(stage_key, {})
            runner_name = stage_info.get("runner") or "-"
            model_name = stage_info.get("model") or "default"
            certainty = stage_info.get("identity_certainty") or "unknown"
            effort_name = stage_info.get("effort") or "default"
            model_display = f"{model_name} ({certainty})" if certainty == "unknown" else model_name
            detail = f"{runner_name} (model={model_display}, effort={effort_name})"
            table.add_row(stage_label, rich_escape(detail))

    council_info = rep.get("council_readiness")
    if isinstance(council_info, dict):
        c_status = str(council_info.get("status") or "")
        c_mode = str(council_info.get("mode") or "")
        c_policy = str(council_info.get("unavailable_seat_policy") or "")
        if c_status == "inapplicable":
            c_cell = f"Inapplicable (mode={c_mode})"
        elif c_status == "ready":
            ready_list = council_info.get("ready_headless_runners")
            ready_desc = (
                ", ".join(str(item) for item in ready_list)
                if isinstance(ready_list, list) and ready_list
                else "ready"
            )
            c_cell = f"OK (mode={c_mode}, policy={c_policy}, ready={ready_desc})"
        elif c_status == "degraded":
            c_cell = f"WARN ({council_info.get('warning') or 'degraded'})"
        else:
            c_cell = f"FAIL ({council_info.get('error') or 'unavailable'})"
        table.add_row("Council Review", rich_escape(c_cell))

    ve_info = rep.get("verify_executor")
    if isinstance(ve_info, dict):
        ve_mode = str(ve_info.get("mode") or "host")
        if ve_mode == VerifyExecutorMode.HOST.value:
            table.add_row("Verify Executor", "OK (host)")
            if ve_info.get("orca_worktree_root_note"):
                table.add_row(
                    "Worktree Root Scope",
                    rich_escape(f"Note ({ve_info['orca_worktree_root_note']})"),
                )
        elif ve_mode == VerifyExecutorMode.DOCKER_RUN.value:
            if ve_info.get("docker_available") and ve_info.get("daemon_reachable"):
                srv_ver = str(ve_info.get("docker_server_version") or "ready")
                ve_cell = (
                    f"OK (docker_run, server={srv_ver}, network={ve_info.get('network')})"
                    if ve_info.get("ok")
                    else f"FAIL (docker_run, server={srv_ver}; check image/mounts below)"
                )
            else:
                ve_err = str(ve_info.get("daemon_error") or "Docker unavailable")
                ve_cell = f"FAIL (docker_run: {ve_err})"
            table.add_row("Verify Executor", rich_escape(ve_cell))

            img_name = str(ve_info.get("image") or "")
            pin_status = str(ve_info.get("image_pin_status") or "floating")
            if ve_info.get("image_present"):
                img_id = str(ve_info.get("image_id") or "")
                short_id = img_id[:19] if img_id else "unknown"
                img_cell = f"OK ({img_name}, {pin_status}, id={short_id})"
            elif not ve_info.get("daemon_reachable"):
                img_cell = f"SKIP ({img_name}, {pin_status}; daemon unreachable)"
            else:
                img_err = str(ve_info.get("image_error") or "not found locally")
                img_cell = f"FAIL ({img_name}, {pin_status}: {img_err})"
            table.add_row("Docker Verify Image", rich_escape(img_cell))

            if ve_info.get("worktree_root"):
                wt_root = str(ve_info["worktree_root"])
                if ve_info.get("worktree_root_ok"):
                    wt_cell = f"OK ({wt_root})"
                else:
                    wt_err = str(ve_info.get("worktree_root_error") or "invalid")
                    wt_cell = f"FAIL ({wt_err})"
                table.add_row("Verify Worktree Root", rich_escape(wt_cell))

            if ve_info.get("orca_worktree_root_note"):
                table.add_row(
                    "Worktree Root Scope",
                    rich_escape(f"Note ({ve_info['orca_worktree_root_note']})"),
                )

            ro_checks = ve_info.get("extra_ro_mounts")
            if isinstance(ro_checks, list) and ro_checks:
                if ve_info.get("extra_ro_mounts_ok"):
                    ro_cell = f"OK ({len(ro_checks)} validated)"
                else:
                    bad_ro = [
                        str(item.get("error") or item.get("host_path"))
                        for item in ro_checks
                        if isinstance(item, dict) and not item.get("ok")
                    ]
                    ro_cell = f"FAIL ({'; '.join(bad_ro)})"
                table.add_row("Extra RO Mounts", rich_escape(ro_cell))

            cm_checks = ve_info.get("cache_mounts")
            if isinstance(cm_checks, list) and cm_checks:
                if ve_info.get("cache_mounts_ok"):
                    cm_cell = f"OK ({len(cm_checks)} validated)"
                else:
                    bad_cm = [
                        str(item.get("error") or item.get("name"))
                        for item in cm_checks
                        if isinstance(item, dict) and not item.get("ok")
                    ]
                    cm_cell = f"FAIL ({'; '.join(bad_cm)})"
                table.add_row("Verify Cache Mounts", rich_escape(cm_cell))
        elif ve_mode == VerifyExecutorMode.DOCKER_EXEC.value:
            ctr_name = str(ve_info.get("container") or "")
            if ve_info.get("docker_available") and ve_info.get("daemon_reachable"):
                srv_ver = str(ve_info.get("docker_server_version") or "ready")
                ve_cell = (
                    f"OK (docker_exec, container={ctr_name}, server={srv_ver})"
                    if ve_info.get("ok")
                    else (
                        f"FAIL (docker_exec, container={ctr_name}, server={srv_ver}; "
                        "check container/mounts below)"
                    )
                )
            else:
                ve_err = str(ve_info.get("daemon_error") or "Docker unavailable")
                ve_cell = f"FAIL (docker_exec: {ve_err})"
            table.add_row("Verify Executor", rich_escape(ve_cell))

            if ve_info.get("container_running"):
                ctr_id = str(ve_info.get("container_id") or "")
                short_cid = ctr_id[:12] if ctr_id else "unknown"
                ctr_cell = f"OK ({ctr_name}, running, id={short_cid})"
            elif not ve_info.get("daemon_reachable"):
                ctr_cell = f"SKIP ({ctr_name}; daemon unreachable)"
            else:
                ctr_err = str(ve_info.get("container_error") or "not running")
                ctr_cell = f"FAIL ({ctr_name}: {ctr_err})"
            table.add_row("Docker Exec Container", rich_escape(ctr_cell))

            mm_checks = ve_info.get("mount_mappings")
            if isinstance(mm_checks, list) and mm_checks:
                if ve_info.get("mount_mappings_ok"):
                    mm_cell = f"OK ({len(mm_checks)} verified)"
                elif not ve_info.get("container_exists"):
                    mm_cell = "SKIP (container unavailable)"
                else:
                    bad_mm = [
                        str(item.get("error") or item.get("host_prefix"))
                        for item in mm_checks
                        if isinstance(item, dict) and not item.get("ok")
                    ]
                    mm_cell = f"FAIL ({'; '.join(bad_mm)})"
                table.add_row("Docker Mount Mappings", rich_escape(mm_cell))

            if ve_info.get("container_exists"):
                if ve_info.get("verify_scratch_root_mapped"):
                    sc_host = str(ve_info.get("verify_scratch_root") or "")
                    sc_ctr = str(ve_info.get("verify_scratch_root_container_path") or "")
                    table.add_row(
                        "Verify Scratch Mapping",
                        rich_escape(f"OK ({sc_host} -> {sc_ctr})"),
                    )
                else:
                    sc_err = str(
                        ve_info.get("verify_scratch_root_error")
                        or "verify_scratch_root not inside verified writable mount"
                    )
                    table.add_row("Verify Scratch Mapping", rich_escape(f"FAIL ({sc_err})"))

                wt_mapped = ve_info.get("worktrees_dir_mapped")
                if wt_mapped is True:
                    wt_host = str(ve_info.get("worktrees_dir") or "")
                    wt_ctr = str(ve_info.get("worktrees_dir_container_path") or "")
                    table.add_row(
                        "Worktree Dir Mapping",
                        rich_escape(f"OK ({wt_host} -> {wt_ctr})"),
                    )
                elif wt_mapped is False:
                    wt_err = str(
                        ve_info.get("worktrees_dir_error")
                        or "worktrees_dir not inside verified writable mount"
                    )
                    table.add_row("Worktree Dir Mapping", rich_escape(f"FAIL ({wt_err})"))

            if ve_info.get("worktree_root"):
                wt_root = str(ve_info["worktree_root"])
                if ve_info.get("worktree_root_ok"):
                    wt_cell = f"OK ({wt_root})"
                else:
                    wt_err = str(ve_info.get("worktree_root_error") or "invalid")
                    wt_cell = f"FAIL ({wt_err})"
                table.add_row("Verify Worktree Root", rich_escape(wt_cell))

            if ve_info.get("orca_worktree_root_note"):
                table.add_row(
                    "Worktree Root Scope",
                    rich_escape(f"Note ({ve_info['orca_worktree_root_note']})"),
                )

            if ve_info.get("trust_boundary_note"):
                table.add_row(
                    "Verify Trust Boundary",
                    rich_escape(f"Note ({ve_info['trust_boundary_note']})"),
                )
        else:
            errs = ve_info.get("errors")
            err_msg = str(errs[0]) if isinstance(errs, list) and errs else f"{ve_mode} unavailable"
            table.add_row("Verify Executor", rich_escape(f"FAIL ({err_msg})"))

    sub_info = rep.get("submodules")
    if isinstance(sub_info, dict) and sub_info.get("checked"):
        sub_mode = str(sub_info.get("mode") or "init")
        mirrors = sub_info.get("mirrors")
        mirror_count = len(mirrors) if isinstance(mirrors, list) else 0
        if sub_info.get("ok"):
            sub_cell = f"OK (mode={sub_mode}, mirrors={mirror_count} validated)"
        else:
            sub_errs = sub_info.get("errors")
            err_detail = (
                "; ".join(str(e) for e in sub_errs)
                if isinstance(sub_errs, list) and sub_errs
                else "invalid mirror"
            )
            sub_cell = f"FAIL (mode={sub_mode}: {err_detail})"
        table.add_row("Submodules", rich_escape(sub_cell))

    res_info = rep.get("research")
    if isinstance(res_info, dict) and res_info.get("checked"):
        research_errors = res_info.get("errors")
        if isinstance(research_errors, list) and research_errors:
            detail = "; ".join(str(err) for err in research_errors)
            table.add_row("Research", rich_escape(f"FAIL ({detail})"))
        docs_info = res_info.get("docs_paths")
        if isinstance(docs_info, dict):
            if docs_info.get("ok"):
                docs_cell = f"OK ({docs_info.get('root')})"
            else:
                docs_cell = f"FAIL ({docs_info.get('error') or 'invalid docs root'})"
            table.add_row("Research Docs Root", rich_escape(docs_cell))
        backends_list = res_info.get("backends")
        if isinstance(backends_list, list):
            for b_item in backends_list:
                if not isinstance(b_item, dict):
                    continue
                b_name = str(b_item.get("name") or "unknown")
                b_kind = str(b_item.get("adapter_kind") or "unregistered")
                b_iso = str(b_item.get("isolation_mode") or "unbound")
                b_sha = str(b_item.get("policy_sha") or "")
                sha_note = f", policy_sha={b_sha[:12]}" if b_sha else ""
                if b_item.get("ok"):
                    b_cell = f"OK (adapter={b_kind}, isolation={b_iso}{sha_note})"
                else:
                    b_errs = b_item.get("errors")
                    err_txt = (
                        "; ".join(str(e) for e in b_errs)
                        if isinstance(b_errs, list) and b_errs
                        else "unavailable"
                    )
                    b_cell = f"FAIL (adapter={b_kind}, isolation={b_iso}: {err_txt})"
                table.add_row(f"Research Backend ({rich_escape(b_name)})", rich_escape(b_cell))

    advisories = rep.get("advisories")
    if isinstance(advisories, list) and advisories:
        for adv in advisories:
            if isinstance(adv, dict):
                title = str(adv.get("title") or adv.get("code") or "Advisory")
                evidence = str(adv.get("evidence") or "")
                table.add_row(
                    "Advisory (non-fatal)",
                    rich_escape(f"{title}: {evidence}" if evidence else title),
                )

    if rep["orca_required"]:
        table.add_row(
            "Orca CLI",
            f"OK ({rich_escape(str(rep['orca_cli_bin']))})"
            if rep["orca_available"]
            else f"FAIL ({rich_escape(str(rep['orca_error'] or rep['orca_cli_bin']))})",
        )
        table.add_row(
            "Orca Runtime Status",
            "OK"
            if rep["orca_status_ok"]
            else f"FAIL ({rich_escape(str(rep['orca_error'] or 'unavailable'))})",
        )
        if rep["orca_available"] and rep["orca_status_ok"] and rep.get("orca_error"):
            table.add_row(
                "Orca Configuration",
                f"FAIL ({rich_escape(str(rep['orca_error']))})",
            )
    if cfg and cfg.github_app is not None:
        key_src = rich_escape(str(rep["github_app_key_source"]))
        app_status = (
            f"OK (app_id={cfg.github_app.app_id}, inst={cfg.github_app.installation_id}, "
            f"source={key_src})"
            if rep["github_app_key_ok"]
            else f"FAIL (missing key: {key_src})"
        )
        table.add_row("GitHub App Auth", app_status)
    if cfg and (cfg.host in {HostKind.GITLAB, HostKind.BITBUCKET} or cfg.host_auth is not None):
        flavor_note = (
            f", flavor={rich_escape(str(rep['host_auth_flavor']))}"
            if rep["host_auth_flavor"]
            else ""
        )
        if rep["host_auth_token_ok"] and not rep["host_auth_error"]:
            auth_status = (
                f"OK (provider={rich_escape(str(rep['host_auth_provider']))}{flavor_note}, "
                f"bot_token={rich_escape(str(rep['host_auth_token_source']))})"
            )
        else:
            err_detail = str(rep["host_auth_error"] or rep["host_auth_token_source"])
            auth_status = f"FAIL ({rich_escape(err_detail)})"
        table.add_row("Host Auth", auth_status)
        if rep["host_auth_human_token_ok"]:
            human_status = f"Available ({rich_escape(str(rep['host_auth_human_token_source']))})"
        elif cfg.host_auth and cfg.host_auth.human_token_env:
            human_status = (
                f"Optional (unset: {rich_escape(str(rep['host_auth_human_token_source']))})"
            )
        else:
            human_status = "Optional (unconfigured)"
        table.add_row("Human Approval Token", human_status)
    if verify_bot:
        if rep["github_app_verified"] and verification is not None:
            repos = ", ".join(verification.repositories) or "(none)"
            table.add_row(
                "GitHub App Live Verify",
                f"OK ({rich_escape(verification.bot_name)}; repos: {rich_escape(repos)})",
            )
        else:
            table.add_row(
                "GitHub App Live Verify",
                f"FAIL ({rich_escape(str(rep['github_app_verify_error']))})",
            )
    console.print(table)
