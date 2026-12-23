"""GitHub App Bot credential installation and live verification CLI commands."""

from __future__ import annotations

import os
import secrets
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.markup import escape as rich_escape
from rich.table import Table

from forgecruise.cli.runtime import (
    JsonOpt,
    ProjectOpt,
    RepoPathOpt,
    _emit_json,
    _fail,
    _format_key_path_for_config,
    _merge_github_app_config,
    console,
    resolve_github_token_provider_cls,
)
from forgecruise.config import (
    ENV_GITHUB_APP_PRIVATE_KEY,
    ENV_GITHUB_APP_PRIVATE_KEY_B64,
    ENV_GITHUB_APP_PRIVATE_KEY_PATH,
    ConfigError,
    GitHubAppConfig,
    ProjectConfig,
    WorkspaceConfig,
    WorkspaceMode,
    config_file_path,
    find_workspace_root,
    load_config,
    load_local_overrides,
    load_workspace_config,
    read_default_workspace_hint,
    resolve_workspace,
    save_config,
    save_workspace_config,
    workspace_config_path,
)
from forgecruise.hosts.github import (
    GitHostError,
    GitHubAppVerification,
    decode_private_key_material,
)


@dataclass(frozen=True)
class _BotSetupTarget:
    mode: WorkspaceMode
    config_root: Path
    config_path: Path
    workspace_config: WorkspaceConfig | None
    single_config: ProjectConfig | None
    effective_github_app: GitHubAppConfig | None
    persisted_github_app: GitHubAppConfig | None
    forbidden_roots: list[Path]


def _resolve_bot_setup_target(
    path: Path | None,
    *,
    project: str | None,
    json_mode: bool,
) -> _BotSetupTarget:
    """Locate single-repo or multi-project config target for `bot setup`."""
    try:
        ctx = resolve_workspace(
            path or Path("."),
            project=project,
            explicit_path=(path is not None),
        )
        forbidden = list(dict.fromkeys([ctx.workspace_root, ctx.target_repo]))
        if ctx.mode == WorkspaceMode.MULTI_PROJECT:
            ws_cfg = load_workspace_config(ctx.workspace_root)
            return _BotSetupTarget(
                mode=WorkspaceMode.MULTI_PROJECT,
                config_root=ctx.workspace_root,
                config_path=workspace_config_path(ctx.workspace_root),
                workspace_config=ws_cfg,
                single_config=None,
                effective_github_app=ctx.config.github_app,
                persisted_github_app=ws_cfg.github_app,
                forbidden_roots=forbidden,
            )
        raw_cfg = load_config(ctx.workspace_root, apply_overrides=False)
        return _BotSetupTarget(
            mode=WorkspaceMode.SINGLE_REPO,
            config_root=ctx.workspace_root,
            config_path=config_file_path(ctx.workspace_root),
            workspace_config=None,
            single_config=raw_cfg,
            effective_github_app=raw_cfg.github_app,
            persisted_github_app=raw_cfg.github_app,
            forbidden_roots=forbidden,
        )
    except ConfigError as exc:
        # Allow running `forgecruise bot setup` at workspace root without `--project`
        if project is None:
            start = (path or Path(".")).expanduser().resolve()
            ws_root = find_workspace_root(start)
            if ws_root is None and path is None:
                hint = read_default_workspace_hint()
                if hint is not None and workspace_config_path(hint).is_file():
                    ws_root = hint
            if ws_root is not None:
                ws_cfg = load_workspace_config(ws_root)
                local_cfg = load_local_overrides(ws_root)
                return _BotSetupTarget(
                    mode=WorkspaceMode.MULTI_PROJECT,
                    config_root=ws_root,
                    config_path=workspace_config_path(ws_root),
                    workspace_config=ws_cfg,
                    single_config=None,
                    effective_github_app=local_cfg.github_app or ws_cfg.github_app,
                    persisted_github_app=ws_cfg.github_app,
                    forbidden_roots=[ws_root],
                )
        _fail(str(exc), json_mode=json_mode, exit_code=2)
        raise AssertionError("unreachable") from exc


def _resolve_bot_config_and_roots(
    path: Path | None,
    *,
    project: str | None,
    json_mode: bool,
) -> tuple[GitHubAppConfig, list[Path]]:
    """Resolve `github_app` from a project context OR top-level `workspace.yaml`."""
    target = _resolve_bot_setup_target(path, project=project, json_mode=json_mode)
    if target.effective_github_app is None:
        _fail(
            f"No `github_app` section configured in `{target.config_path}`.",
            json_mode=json_mode,
            exit_code=1,
        )
        raise AssertionError("unreachable")
    return target.effective_github_app, target.forbidden_roots


def _write_private_key_atomically(dest_path: Path, pem_bytes: bytes) -> None:
    """Atomically persist a private key file with strict `0600` permissions."""
    parent_existed = dest_path.parent.exists()
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if not parent_existed:
        os.chmod(dest_path.parent, 0o700)

    tmp_path = dest_path.parent / f".{dest_path.name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(pem_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, dest_path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _render_bot_verification(verification: GitHubAppVerification) -> None:
    table = Table(title="ForgeCruise GitHub App Bot Verification")
    table.add_column("Field", style="bold")
    table.add_column("Value")
    identity = (
        f"{verification.bot_name} <{verification.bot_email}>"
        if verification.bot_email
        else verification.bot_name
    )
    perms = ", ".join(f"{k}:{v}" for k, v in verification.permissions.items()) or "(none)"
    repos = ", ".join(verification.repositories) or "(none)"
    table.add_row("Bot Identity", rich_escape(identity))
    table.add_row("App ID", str(verification.app_id))
    table.add_row("Installation ID", str(verification.installation_id))
    table.add_row("Key Source", rich_escape(verification.key_source))
    table.add_row("Token Expires At", rich_escape(verification.expires_at or "-"))
    table.add_row("Permissions", rich_escape(perms))
    table.add_row("Repositories", rich_escape(repos))
    console.print(table)


def cmd_bot_verify(
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Verify GitHub App Bot token minting and repository permissions (env var or file key)."""
    gh_app, _forbidden_roots = _resolve_bot_config_and_roots(
        path, project=project, json_mode=json_mode
    )
    try:
        verification = resolve_github_token_provider_cls()(gh_app).verify_installation()
    except GitHostError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    if json_mode:
        _emit_json({"ok": True, **verification.model_dump(mode="json")})
    else:
        _render_bot_verification(verification)


def cmd_bot_setup(
    key_file: Annotated[
        Path | None,
        typer.Option("--key-file", help="Import an existing GitHub App .pem file."),
    ] = None,
    from_env: Annotated[
        bool,
        typer.Option(
            "--from-env",
            help="Import key from FORGECRUISE_GITHUB_APP_PRIVATE_KEY(_B64) into local disk.",
        ),
    ] = False,
    from_stdin: Annotated[
        bool,
        typer.Option("--stdin", help="Read raw PEM or base64-encoded PEM from stdin."),
    ] = False,
    dest: Annotated[
        Path | None,
        typer.Option(
            "--dest",
            help="Destination key path (defaults to `github_app.private_key_path`).",
        ),
    ] = None,
    app_id: Annotated[
        int | None,
        typer.Option("--app-id", help="GitHub App ID to create/update in `github_app` config."),
    ] = None,
    installation_id: Annotated[
        int | None,
        typer.Option(
            "--installation-id",
            help="GitHub App installation ID to create/update in `github_app` config.",
        ),
    ] = None,
    bot_name: Annotated[
        str | None,
        typer.Option("--bot-name", help="GitHub App Bot display name for `github_app` config."),
    ] = None,
    bot_email: Annotated[
        str | None,
        typer.Option("--bot-email", help="GitHub App Bot commit email for `github_app` config."),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite an existing private key file at destination."),
    ] = False,
    verify: Annotated[
        bool,
        typer.Option(
            "--verify/--no-verify",
            help="Run live GitHub App token & repo verification after saving the key.",
        ),
    ] = True,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Install a GitHub App Bot private key securely (`chmod 600`) and verify access."""
    source_count = int(key_file is not None) + int(from_env) + int(from_stdin)
    if source_count > 1:
        _fail(
            "Specify at most one of `--key-file`, `--from-env`, or `--stdin`.",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    target = _resolve_bot_setup_target(path, project=project, json_mode=json_mode)
    has_metadata_flags = any(
        val is not None for val in (app_id, installation_id, bot_name, bot_email)
    )

    if has_metadata_flags:
        dest_config_str = (
            _format_key_path_for_config(dest, dest.expanduser().resolve())
            if dest is not None
            else None
        )
        merged_gh_app = _merge_github_app_config(
            target.persisted_github_app,
            app_id=app_id,
            installation_id=installation_id,
            bot_name=bot_name,
            bot_email=bot_email,
            private_key_path=dest_config_str,
            json_mode=json_mode,
        )
        assert merged_gh_app is not None
        gh_app = merged_gh_app
        config_updated = True
    else:
        if target.effective_github_app is None:
            _fail(
                f"No `github_app` section configured in `{target.config_path}`. "
                "Pass `--app-id` and `--installation-id` to configure it in one step.",
                json_mode=json_mode,
                exit_code=1,
            )
            return
        gh_app = target.effective_github_app
        config_updated = False

    target_path = (
        dest.expanduser().resolve()
        if dest is not None
        else gh_app.resolved_private_key_path().resolve()
    )
    for forbidden in target.forbidden_roots:
        if target_path.is_relative_to(forbidden):
            _fail(
                f"Refusing to write private key inside repository {forbidden}; "
                "store keys outside Git (e.g. ~/.config/forgecruise/bot.pem).",
                json_mode=json_mode,
                exit_code=1,
            )
            return
    if target_path.exists() and not force:
        _fail(
            f"Private key already exists at {target_path}. Pass `--force` to overwrite.",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    try:
        if key_file is not None:
            src_path = key_file.expanduser()
            if not src_path.is_file():
                _fail(f"Key file not found: {src_path}", json_mode=json_mode, exit_code=1)
                return
            pem_bytes = decode_private_key_material(
                src_path.read_text(encoding="utf-8"), encoding="auto"
            )
            input_source = f"file:{src_path}"
        elif from_env:
            raw_pem = os.environ.get(ENV_GITHUB_APP_PRIVATE_KEY, "").strip()
            raw_b64 = os.environ.get(ENV_GITHUB_APP_PRIVATE_KEY_B64, "").strip()
            if raw_pem:
                pem_bytes = decode_private_key_material(raw_pem, encoding="pem")
                input_source = f"env:{ENV_GITHUB_APP_PRIVATE_KEY}"
            elif raw_b64:
                pem_bytes = decode_private_key_material(raw_b64, encoding="base64")
                input_source = f"env:{ENV_GITHUB_APP_PRIVATE_KEY_B64}"
            else:
                _fail(
                    f"Neither {ENV_GITHUB_APP_PRIVATE_KEY} nor "
                    f"{ENV_GITHUB_APP_PRIVATE_KEY_B64} is set.",
                    json_mode=json_mode,
                    exit_code=1,
                )
                return
        elif from_stdin or not sys.stdin.isatty():
            pem_bytes = decode_private_key_material(sys.stdin.read(), encoding="auto")
            input_source = "stdin"
        else:
            entered = typer.prompt(
                "Path to GitHub App .pem file (leave empty to paste PEM/base64)",
                default="",
                show_default=False,
            ).strip()
            if entered:
                src_path = Path(entered).expanduser()
                if not src_path.is_file():
                    _fail(f"Key file not found: {src_path}", json_mode=json_mode, exit_code=1)
                    return
                pem_bytes = decode_private_key_material(
                    src_path.read_text(encoding="utf-8"), encoding="auto"
                )
                input_source = f"file:{src_path}"
            else:
                console.print(
                    "Paste PEM or base64 private key, then press Ctrl-D on an empty line:"
                )
                pem_bytes = decode_private_key_material(sys.stdin.read(), encoding="auto")
                input_source = "stdin"
    except (GitHostError, OSError, UnicodeDecodeError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    try:
        _write_private_key_atomically(target_path, pem_bytes)
    except OSError as exc:
        _fail(f"Failed to write private key to {target_path}: {exc}", json_mode=json_mode)
        return

    if config_updated:
        if target.mode == WorkspaceMode.MULTI_PROJECT:
            assert target.workspace_config is not None
            updated_ws = target.workspace_config.model_copy(update={"github_app": gh_app})
            save_workspace_config(target.config_root, updated_ws)
        else:
            assert target.single_config is not None
            updated_single = target.single_config.model_copy(update={"github_app": gh_app})
            save_config(target.config_root, updated_single)

    verification: GitHubAppVerification | None = None
    if verify:
        verify_cfg = gh_app.model_copy(update={"private_key_path": str(target_path)})
        verify_env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in {
                ENV_GITHUB_APP_PRIVATE_KEY,
                ENV_GITHUB_APP_PRIVATE_KEY_B64,
                ENV_GITHUB_APP_PRIVATE_KEY_PATH,
            }
        }
        try:
            verification = resolve_github_token_provider_cls()(
                verify_cfg, env=verify_env
            ).verify_installation()
        except GitHostError as exc:
            _fail(
                f"Saved key to {target_path}, but live verification failed: {exc}",
                json_mode=json_mode,
                exit_code=1,
            )
            return

    payload: dict[str, Any] = {
        "ok": True,
        "key_path": str(target_path),
        "mode": "0600",
        "input_source": input_source,
        "config_updated": config_updated,
        "verified": verification is not None,
        "verification": verification.model_dump(mode="json") if verification else None,
    }
    if json_mode:
        _emit_json(payload)
    else:
        if config_updated:
            console.print(
                f"[green]Updated `github_app`[/green] in [bold]{target.config_path}[/bold]"
            )
        console.print(
            f"[green]Installed GitHub App private key[/green] at [bold]{target_path}[/bold] "
            f"(mode 0600, source: {input_source})"
        )
        if verification is not None:
            _render_bot_verification(verification)


def register_bot_commands(bot_app: typer.Typer) -> None:
    """Register `bot verify` and `bot setup` commands."""
    bot_app.command("verify")(cmd_bot_verify)
    bot_app.command("setup")(cmd_bot_setup)
