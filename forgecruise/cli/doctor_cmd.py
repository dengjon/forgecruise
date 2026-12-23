"""Environment, config, Git host, runner, ADE, and handoff health diagnostic CLI command."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.markup import escape as rich_escape
from rich.table import Table

from forgecruise import __version__
from forgecruise.ade.orca import OrcaCLIError, resolve_orca_cli_bin
from forgecruise.cli.runtime import (
    JsonOpt,
    ProjectOpt,
    RepoPathOpt,
    TargetRepoOpt,
    _emit_json,
    console,
    resolve_github_token_provider_cls,
    resolve_orca_cli_client_cls,
)
from forgecruise.config import (
    ConfigError,
    HostKind,
    OrcaConfig,
    ProjectConfig,
    RunnerKind,
    SandboxKind,
    WorkspaceContext,
    is_engine_version_compatible,
    resolve_workspace,
)
from forgecruise.hosts.github import GitHostError, GitHubAppVerification


def cmd_doctor(
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    verify_bot: Annotated[
        bool,
        typer.Option(
            "--verify-bot",
            help="Verify live GitHub App token minting and accessible repositories.",
        ),
    ] = False,
    json_mode: JsonOpt = False,
) -> None:
    """Verify Python, Git, optional `gh`/`codex`/`agy`/`openssl`, and workspace config validity."""
    git_bin = shutil.which("git")
    gh_bin = shutil.which("gh")
    codex_bin = shutil.which("codex")
    agy_bin = shutil.which("agy")
    openssl_bin = shutil.which("openssl")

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
        config_ok = True
    except ConfigError as exc:
        config_error = str(exc)

    engine_version_ok = True
    min_engine_version: str | None = None
    if ctx is not None and ctx.workspace_config and ctx.workspace_config.min_engine_version:
        min_engine_version = ctx.workspace_config.min_engine_version
        engine_version_ok = is_engine_version_compatible(__version__, min_engine_version)

    git_ok = False
    git_repo_ok = False
    managed_repo_synced: bool | None = None
    target_check_dir = ctx.target_repo if ctx is not None else (path or Path(".")).resolve()
    if git_bin:
        ver_proc = subprocess.run([git_bin, "--version"], capture_output=True, text=True)
        git_ok = ver_proc.returncode == 0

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
                # Managed clone not yet synced; do not block `doctor --verify-bot` pre-sync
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

    runner_bin_ok = True
    if cfg and cfg.runner == RunnerKind.ANTIGRAVITY:
        runner_bin_ok = agy_bin is not None
    elif cfg and cfg.runner == RunnerKind.CODEX:
        runner_bin_ok = codex_bin is not None

    review_runner_bin_ok = True
    if cfg and cfg.review_runner == RunnerKind.ANTIGRAVITY:
        review_runner_bin_ok = agy_bin is not None
    elif cfg and cfg.review_runner == RunnerKind.CODEX:
        review_runner_bin_ok = codex_bin is not None

    orca_required = bool(
        cfg
        and (
            cfg.sandbox == SandboxKind.ORCA
            or cfg.runner == RunnerKind.ORCA
            or cfg.review_runner == RunnerKind.ORCA
        )
    )
    orca_cli_bin: str | None = None
    orca_available: bool | None = None
    orca_status_ok: bool | None = None
    orca_status_payload: dict[str, Any] | None = None
    orca_error: str | None = None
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
            else:
                client = resolve_orca_cli_client_cls()(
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
                if app_info is not None and app_info.get("running") is False:
                    orca_status_ok = False
                    orca_error = "Orca runtime reports app.running=false"
                else:
                    orca_status_ok = True
        except OrcaCLIError as exc:
            if orca_available is None:
                orca_available = False
            orca_status_ok = False
            orca_error = str(exc)
        orca_ok = bool(orca_available and orca_status_ok)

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
                verification = resolve_github_token_provider_cls()(
                    cfg.github_app
                ).verify_installation()
                github_app_verified = True
            except GitHostError as exc:
                github_app_verified = False
                github_app_verify_error = str(exc)

    healthy = (
        py_ok
        and git_ok
        and git_repo_ok
        and config_ok
        and engine_version_ok
        and runner_bin_ok
        and review_runner_bin_ok
        and orca_ok
        and host_bin_ok
        and host_auth_ok
        and github_app_key_ok
        and openssl_ok
        and (github_app_verified is not False)
    )
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    report = {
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
        "gh_available": gh_bin is not None,
        "openssl_available": openssl_bin is not None,
        "codex_available": codex_bin is not None,
        "antigravity_available": agy_bin is not None,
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
        "host": cfg.host.value if cfg else None,
    }
    if json_mode:
        _emit_json(report)
    else:
        table = Table(title="ForgeCruise Environment Doctor")
        table.add_column("Check", style="bold")
        table.add_column("Status")
        table.add_row("Python >= 3.12", "OK" if py_ok else "FAIL")
        if ctx is not None:
            mode_label = (
                f"{ctx.mode.value} (project={ctx.project_id})" if ctx.project_id else ctx.mode.value
            )
            table.add_row("Workspace Mode", rich_escape(mode_label))
            table.add_row("Target Repository", rich_escape(str(ctx.target_repo)))
        if min_engine_version:
            ver_status = (
                f"OK ({__version__} >= {min_engine_version})"
                if engine_version_ok
                else f"FAIL ({__version__} < {min_engine_version})"
            )
            table.add_row("Engine Version", ver_status)
        if managed_repo_synced is False and ctx is not None:
            sync_hint = f"forgecruise project sync {ctx.project_id}"
            table.add_row("Git CLI & Target Repo", f"OK (pending sync: {sync_hint})")
        else:
            table.add_row("Git CLI & Worktree", "OK" if (git_ok and git_repo_ok) else "FAIL")
        table.add_row("Configuration", "OK" if config_ok else rich_escape(config_error))
        table.add_row("GitHub CLI (gh)", "Available" if gh_bin else "Optional (not found)")
        table.add_row(
            "OpenSSL CLI (openssl)",
            "Available"
            if openssl_bin
            else ("FAIL (required for GitHub App)" if github_app_configured else "Optional"),
        )
        table.add_row("Antigravity CLI (agy)", "Available" if agy_bin else "Optional (not found)")
        table.add_row("Codex CLI (codex)", "Available" if codex_bin else "Optional (not found)")
        if orca_required:
            table.add_row(
                "Orca CLI",
                f"OK ({rich_escape(str(orca_cli_bin))})"
                if orca_available
                else f"FAIL ({rich_escape(str(orca_error or orca_cli_bin))})",
            )
            table.add_row(
                "Orca Runtime Status",
                "OK"
                if orca_status_ok
                else f"FAIL ({rich_escape(str(orca_error or 'unavailable'))})",
            )
        if cfg and cfg.github_app is not None:
            app_status = (
                f"OK (app_id={cfg.github_app.app_id}, inst={cfg.github_app.installation_id}, "
                f"source={github_app_key_source})"
                if github_app_key_ok
                else f"FAIL (missing key: {github_app_key_source})"
            )
            table.add_row("GitHub App Auth", app_status)
        if cfg and (cfg.host in {HostKind.GITLAB, HostKind.BITBUCKET} or cfg.host_auth is not None):
            flavor_note = f", flavor={host_auth_flavor}" if host_auth_flavor else ""
            if host_auth_ok:
                auth_status = (
                    f"OK (provider={host_auth_provider}{flavor_note}, "
                    f"bot_token={host_auth_token_source})"
                )
            else:
                auth_status = (
                    f"FAIL ({rich_escape(host_auth_error or str(host_auth_token_source))})"
                )
            table.add_row("Host Auth", auth_status)
            if host_auth_human_token_ok:
                human_status = f"Available ({host_auth_human_token_source})"
            elif cfg.host_auth and cfg.host_auth.human_token_env:
                human_status = f"Optional (unset: {host_auth_human_token_source})"
            else:
                human_status = "Optional (unconfigured)"
            table.add_row("Human Approval Token", human_status)
        if verify_bot:
            if github_app_verified and verification is not None:
                repos = ", ".join(verification.repositories) or "(none)"
                table.add_row(
                    "GitHub App Live Verify",
                    f"OK ({rich_escape(verification.bot_name)}; repos: {rich_escape(repos)})",
                )
            else:
                table.add_row(
                    "GitHub App Live Verify",
                    f"FAIL ({rich_escape(str(github_app_verify_error))})",
                )
        console.print(table)

    if not healthy:
        raise typer.Exit(code=1 if git_ok else 2)


def register_doctor_command(app: typer.Typer) -> None:
    """Register top-level `doctor` command."""
    app.command("doctor")(cmd_doctor)
