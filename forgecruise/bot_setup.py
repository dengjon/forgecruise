"""Hardened GitHub App Bot key installation, atomic verification, and rollback (`bot setup`)."""

from __future__ import annotations

import contextlib
import os
import secrets
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markup import escape as rich_escape
from rich.table import Table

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
    list_workspace_projects,
    load_config,
    load_local_overrides,
    load_workspace_config,
    load_workspace_project_context,
    read_default_workspace_hint,
    resolve_workspace,
    save_config,
    save_workspace_config,
    state_dir_path,
    workspace_config_path,
)
from forgecruise.hosts.github import (
    GitHostError,
    GitHubAppTokenProvider,
    GitHubAppVerification,
    decode_private_key_material,
)
from forgecruise.projections import redact_text
from forgecruise.scaffold import ScaffoldError, merge_github_app_config
from forgecruise.scheduler import ProcessFileLock


class BotSetupError(RuntimeError):
    """Raised when `bot setup` or `bot verify` fails validation, security, or verification."""

    def __init__(self, message: str, *, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


@dataclass(frozen=True)
class BotSetupTarget:
    """Resolved single-repo or multi-project target for `bot setup` / `bot verify`."""

    mode: WorkspaceMode
    config_root: Path
    config_path: Path
    workspace_config: WorkspaceConfig | None
    single_config: ProjectConfig | None
    effective_github_app: GitHubAppConfig | None
    persisted_github_app: GitHubAppConfig | None
    forbidden_roots: list[Path]


def _collect_canonical_workspace_forbidden_roots(ws_root: Path) -> list[Path]:
    """Resolve canonical physical paths covering control-plane root and ALL registered repos."""
    roots: list[Path] = []
    seen: set[Path] = set()

    def _add(candidate: Path) -> None:
        resolved = candidate.expanduser().resolve()
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)

    _add(ws_root)
    for proj_id in list_workspace_projects(ws_root):
        try:
            proj_ctx = load_workspace_project_context(ws_root, proj_id)
        except ConfigError:
            continue
        _add(proj_ctx.target_repo)
        _add(proj_ctx.control_root)
    return roots


def resolve_bot_setup_target(
    path: Path | None,
    *,
    project: str | None = None,
) -> BotSetupTarget:
    """Locate single-repo or multi-project config target and canonical forbidden roots."""
    try:
        ctx = resolve_workspace(
            path or Path("."),
            project=project,
            explicit_path=(path is not None),
        )
        if ctx.mode == WorkspaceMode.MULTI_PROJECT:
            ws_cfg = load_workspace_config(ctx.workspace_root)
            forbidden = _collect_canonical_workspace_forbidden_roots(ctx.workspace_root)
            resolved_target = ctx.target_repo.expanduser().resolve()
            if resolved_target not in forbidden:
                forbidden.append(resolved_target)
            return BotSetupTarget(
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
        forbidden = list(
            dict.fromkeys(
                [
                    ctx.workspace_root.expanduser().resolve(),
                    ctx.target_repo.expanduser().resolve(),
                ]
            )
        )
        return BotSetupTarget(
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
        if project is None:
            start = (path or Path(".")).expanduser().resolve()
            ws_root = find_workspace_root(start)
            if ws_root is None and path is None:
                hint = read_default_workspace_hint()
                if hint is not None and workspace_config_path(hint).is_file():
                    ws_root = hint
            if ws_root is not None:
                try:
                    ws_cfg = load_workspace_config(ws_root)
                    local_cfg = load_local_overrides(ws_root)
                    forbidden = _collect_canonical_workspace_forbidden_roots(ws_root)
                except ConfigError as inner:
                    raise BotSetupError(str(inner), exit_code=2) from inner
                return BotSetupTarget(
                    mode=WorkspaceMode.MULTI_PROJECT,
                    config_root=ws_root,
                    config_path=workspace_config_path(ws_root),
                    workspace_config=ws_cfg,
                    single_config=None,
                    effective_github_app=local_cfg.resolve_github_app(ws_cfg.github_app),
                    persisted_github_app=ws_cfg.github_app,
                    forbidden_roots=forbidden,
                )
        raise BotSetupError(str(exc), exit_code=2) from exc


def format_key_path_for_config(raw_path: Path, resolved_path: Path) -> str:
    """Preserve `~` shorthand when user passed a home-relative `--dest` path."""
    raw_text = str(raw_path)
    if raw_text.startswith("~"):
        return raw_text
    return str(resolved_path)


def _mkdir_secure_parents(parent_dir: Path) -> None:
    """Create missing parent directories, assigning strict `0o700` to every newly created dir."""
    missing: list[Path] = []
    probe = parent_dir
    while not probe.exists():
        missing.append(probe)
        if probe.parent == probe:
            break
        probe = probe.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)
        os.chmod(directory, 0o700)


def _write_temp_key_file(parent_dir: Path, base_name: str, pem_bytes: bytes) -> Path:
    """Write candidate private key material to a `0o600` temp file with `O_NOFOLLOW`."""
    _mkdir_secure_parents(parent_dir)
    tmp_path = parent_dir / f".{base_name}.{secrets.token_hex(8)}.tmp"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(tmp_path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(pem_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        return tmp_path
    except Exception:
        with contextlib.suppress(OSError):
            if tmp_path.exists():
                tmp_path.unlink()
        raise


def _restore_key_file(target_path: Path, prior_bytes: bytes | None, prior_mode: int | None) -> None:
    """Restore previous key file state cleanly if config commit fails after key replacement."""
    if prior_bytes is None:
        with contextlib.suppress(OSError):
            if target_path.exists():
                target_path.unlink()
        return
    tmp_restore = _write_temp_key_file(target_path.parent, target_path.name, prior_bytes)
    try:
        if prior_mode is not None:
            os.chmod(tmp_restore, prior_mode)
        os.replace(tmp_restore, target_path)
    except Exception:
        with contextlib.suppress(OSError):
            if tmp_restore.exists():
                tmp_restore.unlink()
        raise


def run_bot_verify(
    path: Path | None = None,
    *,
    project: str | None = None,
    token_provider_cls: type[Any] | None = None,
) -> GitHubAppVerification:
    """Verify configured GitHub App token minting and repository permissions."""
    target = resolve_bot_setup_target(path, project=project)
    if target.effective_github_app is None:
        raise BotSetupError(
            f"No `github_app` section configured in `{target.config_path}`.",
            exit_code=1,
        )
    provider_cls = token_provider_cls or GitHubAppTokenProvider
    try:
        return provider_cls(target.effective_github_app).verify_installation()
    except GitHostError as exc:
        raise BotSetupError(redact_text(str(exc)), exit_code=1) from exc


def run_bot_setup(
    *,
    path: Path | None = None,
    project: str | None = None,
    key_file: Path | None = None,
    from_env: bool = False,
    from_stdin: bool = False,
    dest: Path | None = None,
    app_id: int | None = None,
    installation_id: int | None = None,
    bot_name: str | None = None,
    bot_email: str | None = None,
    force: bool = False,
    verify: bool = True,
    prompt_fn: Callable[[], str] | None = None,
    stdin_read_fn: Callable[[], str] | None = None,
    stdin_isatty_fn: Callable[[], bool] | None = None,
    token_provider_cls: type[Any] | None = None,
) -> tuple[dict[str, Any], BotSetupTarget, GitHubAppVerification | None]:
    """Atomically validate, verify, and persist a GitHub App Bot private key and config."""
    source_count = int(key_file is not None) + int(from_env) + int(from_stdin)
    if source_count > 1:
        raise BotSetupError(
            "Specify at most one of `--key-file`, `--from-env`, or `--stdin`.",
            exit_code=1,
        )

    target = resolve_bot_setup_target(path, project=project)
    lock_path = state_dir_path(target.config_root) / "config.lock"
    provider_cls = token_provider_cls or GitHubAppTokenProvider

    with ProcessFileLock(
        lock_path,
        mode="bot_setup",
        scope=f"config:{target.config_root}",
    ):
        has_metadata_flags = any(
            val is not None for val in (app_id, installation_id, bot_name, bot_email)
        )

        # Resolve raw destination BEFORE canonicalizing so symlinks are caught explicitly.
        if dest is not None:
            raw_dest = dest.expanduser()
        elif target.effective_github_app is not None:
            raw_dest = target.effective_github_app.resolved_private_key_path()
        else:
            raw_dest = GitHubAppConfig(app_id=1, installation_id=1).resolved_private_key_path()

        if os.path.islink(raw_dest):
            raise BotSetupError(
                f"Refusing to write private key to symlink target {raw_dest}; "
                "provide a regular file path outside Git.",
                exit_code=1,
            )

        canonical_dest = raw_dest.resolve()
        if canonical_dest.is_dir():
            raise BotSetupError(
                f"Destination key path {canonical_dest} is a directory, not a file.",
                exit_code=1,
            )

        dest_config_str = (
            format_key_path_for_config(dest, canonical_dest) if dest is not None else None
        )

        if has_metadata_flags:
            try:
                merged_gh_app = merge_github_app_config(
                    target.persisted_github_app,
                    app_id=app_id,
                    installation_id=installation_id,
                    bot_name=bot_name,
                    bot_email=bot_email,
                    private_key_path=dest_config_str,
                )
            except ScaffoldError as exc:
                raise BotSetupError(str(exc), exit_code=1) from exc
            assert merged_gh_app is not None
            gh_app = merged_gh_app
            config_updated = True
        else:
            if target.effective_github_app is None:
                raise BotSetupError(
                    f"No `github_app` section configured in `{target.config_path}`. "
                    "Pass `--app-id` and `--installation-id` to configure it in one step.",
                    exit_code=1,
                )
            if dest_config_str is not None and target.persisted_github_app is not None:
                # Persist `--dest` even when metadata flags are omitted.
                gh_app = target.persisted_github_app.model_copy(
                    update={"private_key_path": dest_config_str}
                )
                config_updated = True
            else:
                gh_app = target.effective_github_app
                config_updated = False

        # Re-evaluate raw/canonical destination against merged config if --dest was omitted.
        if dest is None:
            raw_dest = gh_app.resolved_private_key_path()
            if os.path.islink(raw_dest):
                raise BotSetupError(
                    f"Refusing to write private key to symlink target {raw_dest}; "
                    "provide a regular file path outside Git.",
                    exit_code=1,
                )
            canonical_dest = raw_dest.resolve()
            if canonical_dest.is_dir():
                raise BotSetupError(
                    f"Destination key path {canonical_dest} is a directory, not a file.",
                    exit_code=1,
                )

        # Reject any destination inside the control-plane repo or ANY registered project's repo.
        for forbidden in target.forbidden_roots:
            if canonical_dest.is_relative_to(forbidden):
                raise BotSetupError(
                    f"Refusing to write private key inside repository {forbidden}; "
                    "store keys outside Git (e.g. ~/.config/forgecruise/bot.pem).",
                    exit_code=1,
                )

        if canonical_dest.exists() and not force:
            raise BotSetupError(
                f"Private key already exists at {canonical_dest}. Pass `--force` to overwrite.",
                exit_code=1,
            )

        # Read and decode candidate private key material.
        read_stdin = stdin_read_fn or sys.stdin.read
        is_tty = stdin_isatty_fn or sys.stdin.isatty
        try:
            if key_file is not None:
                src_path = key_file.expanduser()
                if not src_path.is_file():
                    raise BotSetupError(f"Key file not found: {src_path}", exit_code=1)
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
                    raise BotSetupError(
                        f"Neither {ENV_GITHUB_APP_PRIVATE_KEY} nor "
                        f"{ENV_GITHUB_APP_PRIVATE_KEY_B64} is set.",
                        exit_code=1,
                    )
            elif from_stdin or not is_tty():
                pem_bytes = decode_private_key_material(read_stdin(), encoding="auto")
                input_source = "stdin"
            else:
                entered = prompt_fn().strip() if prompt_fn is not None else ""
                if entered:
                    src_path = Path(entered).expanduser()
                    if not src_path.is_file():
                        raise BotSetupError(f"Key file not found: {src_path}", exit_code=1)
                    pem_bytes = decode_private_key_material(
                        src_path.read_text(encoding="utf-8"), encoding="auto"
                    )
                    input_source = f"file:{src_path}"
                else:
                    pem_bytes = decode_private_key_material(read_stdin(), encoding="auto")
                    input_source = "stdin"
        except BotSetupError:
            raise
        except (GitHostError, OSError, UnicodeDecodeError) as exc:
            raise BotSetupError(redact_text(str(exc)), exit_code=1) from exc

        # Stage candidate key into a 0600 temp file and verify BEFORE replacing existing key/config.
        tmp_key_path: Path | None = None
        verification: GitHubAppVerification | None = None
        try:
            try:
                tmp_key_path = _write_temp_key_file(
                    canonical_dest.parent,
                    canonical_dest.name,
                    pem_bytes,
                )
            except OSError as exc:
                raise BotSetupError(
                    f"Failed to stage private key at {canonical_dest}: {exc}",
                    exit_code=1,
                ) from exc

            if verify:
                verify_cfg = gh_app.model_copy(update={"private_key_path": str(tmp_key_path)})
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
                    verification = provider_cls(verify_cfg, env=verify_env).verify_installation()
                except GitHostError as exc:
                    raise BotSetupError(
                        f"Candidate key verification failed (existing key and config unchanged): "
                        f"{redact_text(str(exc))}",
                        exit_code=1,
                    ) from exc

            # Snapshot existing key bytes/mode for rollback in case config commit fails.
            prior_bytes: bytes | None = None
            prior_mode: int | None = None
            if os.path.islink(raw_dest):
                raise BotSetupError(
                    f"Refusing to replace symlink target {raw_dest}.",
                    exit_code=1,
                )
            if canonical_dest.is_file():
                prior_bytes = canonical_dest.read_bytes()
                prior_mode = stat.S_IMODE(canonical_dest.stat().st_mode)

            try:
                os.replace(tmp_key_path, canonical_dest)
                tmp_key_path = None
            except OSError as exc:
                raise BotSetupError(
                    f"Failed to write private key to {canonical_dest}: {exc}",
                    exit_code=1,
                ) from exc

            if config_updated:
                try:
                    if target.mode == WorkspaceMode.MULTI_PROJECT:
                        assert target.workspace_config is not None
                        updated_ws = target.workspace_config.model_copy(
                            update={"github_app": gh_app}
                        )
                        save_workspace_config(target.config_root, updated_ws)
                    else:
                        assert target.single_config is not None
                        updated_single = target.single_config.model_copy(
                            update={"github_app": gh_app}
                        )
                        save_config(target.config_root, updated_single)
                except Exception as exc:
                    with contextlib.suppress(Exception):
                        _restore_key_file(canonical_dest, prior_bytes, prior_mode)
                    raise BotSetupError(
                        f"Failed to persist config to {target.config_path} "
                        f"(restored prior key state): {redact_text(str(exc))}",
                        exit_code=1,
                    ) from exc
        finally:
            if tmp_key_path is not None:
                with contextlib.suppress(OSError):
                    if tmp_key_path.exists():
                        tmp_key_path.unlink()

        payload: dict[str, Any] = {
            "ok": True,
            "key_path": str(canonical_dest),
            "mode": "0600",
            "input_source": input_source,
            "config_updated": config_updated,
            "verified": verification is not None,
            "verification": verification.model_dump(mode="json") if verification else None,
        }
        return payload, target, verification


def render_bot_verification(verification: GitHubAppVerification, console: Console) -> None:
    """Render GitHub App verification details into a Rich table with markup escaping."""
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
