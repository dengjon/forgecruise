"""Workspace and single-repo scaffolding helpers extracted from CLI."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import ValidationError

from forgecruise import __version__
from forgecruise.config import (
    BoundaryPolicyConfig,
    GitHubAppConfig,
    HostKind,
    ProjectConfig,
    RunnerKind,
    WorkspaceConfig,
    config_file_path,
    load_config,
    load_workspace_config,
    runtime_db_path,
    save_config,
    save_workspace_config,
    specs_root_path,
    workspace_config_path,
)
from forgecruise.models import AllowedPathsMode, TestIntegrityMode
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore

MODERN_SCAFFOLD_PROTECTED_PATHS: tuple[str, ...] = (".github/", ".forgecruise/")


def modern_scaffold_boundary_policy() -> BoundaryPolicyConfig:
    """Return modern default boundary policy for newly scaffolded repositories/workspaces."""
    return BoundaryPolicyConfig(
        allowed_paths_mode=AllowedPathsMode.ADVISORY,
        test_integrity_mode=TestIntegrityMode.AUDIT,
    )


class ScaffoldError(ValueError):
    """Raised when initializing a repository or control-plane workspace fails validation."""


def ensure_gitignore_lines(repo_root: Path, required_lines: list[str]) -> None:
    """Append missing gitignore entries cleanly without duplicating existing lines."""
    gitignore = repo_root / ".gitignore"
    existing = gitignore.read_text(encoding="utf-8").splitlines() if gitignore.is_file() else []
    existing_set = {line.strip() for line in existing}
    additions = [line for line in required_lines if line not in existing_set]
    if not additions:
        return
    if existing and existing[-1].strip():
        existing.append("")
    existing.extend(additions)
    gitignore.write_text("\n".join(existing).rstrip() + "\n", encoding="utf-8")


def merge_github_app_config(
    existing: GitHubAppConfig | None,
    *,
    app_id: int | None,
    installation_id: int | None,
    bot_name: str | None,
    bot_email: str | None,
    private_key_path: str | None,
) -> GitHubAppConfig | None:
    """Merge optional CLI GitHub App flags onto an existing config, validating via Pydantic."""
    has_any = any(
        val is not None for val in (app_id, installation_id, bot_name, bot_email, private_key_path)
    )
    if not has_any:
        return existing

    if existing is None:
        if app_id is None or installation_id is None:
            raise ScaffoldError(
                "Provide both `--app-id` and `--installation-id` when configuring "
                "`github_app` for the first time."
            )
        payload: dict[str, Any] = {
            "app_id": app_id,
            "installation_id": installation_id,
        }
        if bot_name is not None:
            payload["bot_name"] = bot_name.strip()
        if bot_email is not None:
            payload["bot_email"] = bot_email.strip() or None
        if private_key_path is not None:
            payload["private_key_path"] = private_key_path.strip()
    else:
        payload = existing.model_dump(mode="python")
        if app_id is not None:
            payload["app_id"] = app_id
        if installation_id is not None:
            payload["installation_id"] = installation_id
        if bot_name is not None:
            payload["bot_name"] = bot_name.strip()
        if bot_email is not None:
            payload["bot_email"] = bot_email.strip() or None
        if private_key_path is not None:
            payload["private_key_path"] = private_key_path.strip()

    try:
        return GitHubAppConfig.model_validate(payload)
    except ValidationError as exc:
        raise ScaffoldError(f"Invalid `github_app` configuration: {exc}") from exc


def render_workspace_readme(workspace_name: str, projects_dir: str) -> str:
    """Render starter README.md for a multi-project control-plane workspace."""
    return f"""# {workspace_name} — ForgeCruise Spec Control Plane

This repository is a dedicated **ForgeCruise multi-project control plane** that stores
Git-versioned Spec contracts and engineering Lessons outside target source repositories.

## Control-Plane Layout

```text
.
├── .forgecruise/
│   ├── workspace.yaml        # Shared defaults (runner, host, github_app, branch/path guards)
│   ├── local.yaml            # Gitignored per-machine overrides (local repo_path, runner)
│   └── state/                # Gitignored managed clones, worktrees, and SQLite WAL DB
├── {projects_dir}/
│   └── <id>/
│       ├── config.yaml       # Target repo_url/repo_path, default_branch, setup/verify cmds
│       └── specs/
│           ├── active/       # In-flight Spec contracts (<ID>-<slug>/spec.md)
│           ├── archive/      # Merged/archived Spec contracts
│           └── lessons/      # Git-persisted Lessons (injected into Coding/Auto-Fix only)
├── AGENTS.md                 # Coding-agent guardrails for this control-plane repo
└── README.md                 # Workspace overview and operator commands
```

- `.forgecruise/workspace.yaml`: shared defaults (`runner`, `host`, `github_app`,
  protected branches and paths).
- `.forgecruise/local.yaml` (gitignored): per-machine overrides such as local `repo_path`
  or temporary `runner`.
- `{projects_dir}/<id>/config.yaml`: per-project `repo_url`/`repo_path`, `default_branch`,
  `setup_cmd`, and `default_verify_cmd`.
- `{projects_dir}/<id>/specs/{{active,archive,lessons}}`: Git-versioned Spec contracts and
  engineering Lessons.

## Core Lifecycle Commands

```bash
# Register and sync a target repository
forgecruise project add <id> --repo-url https://github.com/org/repo.git --sync
forgecruise project sync <id>

# Author, validate, and approve a Spec contract
forgecruise spec new feat my-change -p <id> --allowed-path src/
forgecruise spec check FEAT-001 -p <id>
forgecruise spec ready FEAT-001 -p <id>
forgecruise spec approve FEAT-001 -p <id>

# Execute autonomously (single pass or local daemon)
forgecruise run once -p <id> --spec FEAT-001
forgecruise run daemon -p <id>

# Configure GitHub App Bot credentials (key stored outside Git with chmod 600)
forgecruise bot setup --app-id <app-id> --installation-id <inst-id> --key-file /path/to/app.pem

# Inspect health and launch the read-only Web Engineering Console
forgecruise doctor -p <id>
forgecruise serve -p <id>
```

## Auto-Discovery via `FORGECRUISE_WORKSPACE`

Export `FORGECRUISE_WORKSPACE` (or write this workspace path to `~/.config/forgecruise/workspace`)
so running `forgecruise` inside any pure target repository clone automatically matches its project
via `git remote origin`:

```bash
export FORGECRUISE_WORKSPACE="/path/to/{workspace_name}"
```
"""


def render_workspace_agents(projects_dir: str) -> str:
    """Render starter AGENTS.md guardrails for a multi-project control-plane workspace."""
    return f"""# Control-Plane Agent Guidelines

This repository is a **ForgeCruise multi-project control-plane workspace**. Follow these
invariants whenever editing files or assisting engineers here:

1. **Specs & Lessons Only**:
   - Keep this repository limited to `.forgecruise/workspace.yaml`,
     `{projects_dir}/<id>/config.yaml`, Spec contracts
     (`{projects_dir}/<id>/specs/{{active,archive}}/`), and Lessons
     (`{projects_dir}/<id>/specs/lessons/`).
   - Do not commit target application source code into this control-plane repository.
2. **CLI-First Workflow**:
   - Prefer `forgecruise` CLI commands (`project add/sync`, `spec new/check/ready/approve`,
     `run once/daemon`, `pr approve`, `lesson distill/activate/archive`, `bot setup/verify`,
     `doctor`) over manual structural edits.
3. **Never Commit Secrets or Machine-Local State**:
   - Never commit `*.pem` private keys, API tokens, `.forgecruise/local.yaml`, or
     `.forgecruise/state/`.
   - Store GitHub App private keys outside Git (for example `~/.config/forgecruise/bot.pem`) via
     `forgecruise bot setup`.
4. **Never Hand-Write Ephemeral Runtime Statuses**:
   - Ephemeral runtime statuses (`active`, `needs_human`) live strictly in SQLite WAL under
     `.forgecruise/state/`.
   - Never hand-write `status: active` or `status: needs_human` into `spec.md`; only Git-persisted
     contract states (`draft`, `review_required`, `ready`, `merged`, `closed`) belong in `spec.md`.
5. **Preserve Path & Review Boundaries**:
   - Keep `allowed_paths` scoped narrowly and never widen `allowed_paths` or
     `authorized_protected_paths` without explicit human review.
"""


def write_workspace_starter_docs(ws_root: Path, ws_cfg: WorkspaceConfig) -> list[str]:
    """Create starter README.md and AGENTS.md only when absent; never overwrite existing files."""
    created: list[str] = []
    workspace_name = ws_root.name or "forgecruise-workspace"
    doc_specs = [
        ("README.md", render_workspace_readme(workspace_name, ws_cfg.projects_dir)),
        ("AGENTS.md", render_workspace_agents(ws_cfg.projects_dir)),
    ]
    for filename, content in doc_specs:
        target = ws_root / filename
        if not target.exists():
            target.write_text(content, encoding="utf-8")
            created.append(filename)
    return created


def render_pr_template() -> str:
    """Render the canonical 8-section `.github/pull_request_template.md` template."""
    lines = [
        "## Summary (ELI5)",
        "",
        "<!-- 1-2 plain-language sentences explaining what changes for users or operators. "
        "No jargon. -->",
        "",
        "## Problem & Why",
        "",
        "<!-- What goes wrong or what capability is missing, and why this design is better "
        "than alternatives considered? -->",
        "",
        "## What Changed",
        "",
        "<!-- Concise bullets covering user/operator behavior before vs after and the core "
        "mechanism changed. -->",
        "-",
        "",
        "## Visual Proof",
        "",
        "<!-- Required for UI / web console changes: attach Before / After screenshots or "
        "recordings using demo/fixture data ONLY (never real user data, paths, accounts, "
        "or tokens). -->",
        "<!-- If there is no visual or interaction change, write `N/A` and briefly say why. -->",
        "",
        "N/A —",
        "",
        "## Verification & Testing",
        "",
        "<!-- Exact commands/checks run and results. Explicitly state what was NOT tested "
        "(e.g., live GitHub App, remote host, real LLM, other OS). -->",
        "",
        "- [ ] Verification commands pass (`ruff check .`, `ruff format --check .`, "
        "`mypy forgecruise`, `pytest -q`, and web build/tests when `web/` or API schemas changed)",
        "- [ ] Added/updated tests fail without this change "
        "(or explained below why no test was added)",
        "- [ ] Unverified scope explicitly listed below",
        "",
        "## Performance",
        "",
        "<!-- Required. Does this change make anything run more often, do more work, "
        "or use more memory/subprocesses?",
        "Consider hot paths: scheduler tick, SQLite queries, git subprocesses, SSE fan-out, "
        "diff/review prompt budgets.",
        "If negligible, complete the sentence below with a concrete reason "
        "(bare `None` or `N/A` fails CI). -->",
        "",
        "None, because",
        "",
        "## Risk & Rollback",
        "",
        "<!-- What could break, for whom, and what crosses a boundary "
        "(SQLite schema, `fc/state`, OpenAPI schema, config compatibility, cross-host)?",
        "State how to roll back (plain `git revert`, or what a revert will NOT undo). -->",
        "",
        "**Level:** <!-- Low | Medium | High -->",
        "",
        "- **Blast radius:**",
        "- **Rollback:**",
        "",
        "## Review & Checklist",
        "",
        "<!-- Optional concise self-review or agent review summary covering architectural "
        "invariants, security/sandbox hygiene, and compatibility. -->",
        "",
        "- [ ] Small, focused diff respecting path boundaries and Core Architectural Invariants",
        "- [ ] Epistemic Reviewer Isolation preserved "
        "(zero Lessons or coding self-notes passed to Independent Review)",
        "- [ ] No secrets, workstation paths, or instance-specific "
        "`.forgecruise/config.yaml` / `specs/` committed",
    ]
    return "\n".join(lines) + "\n"


def write_pr_template(root: Path) -> bool:
    """Create `.github/pull_request_template.md` when absent; never overwrite an existing file."""
    target = root.expanduser().resolve() / ".github" / "pull_request_template.md"
    if target.parent.is_symlink():
        raise ScaffoldError("Refusing to write a PR template through a .github symlink")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with target.open("x", encoding="utf-8") as stream:
            stream.write(render_pr_template())
    except FileExistsError:
        return False
    return True


def init_single_repo(
    root: Path,
    *,
    project_name: str | None = None,
    default_branch: str = "main",
    pr_template: bool = False,
) -> dict[str, Any]:
    """Initialize standalone single-repo `.forgecruise/config.yaml`, `specs/`, and runtime DB."""
    resolved = root.expanduser().resolve()
    if workspace_config_path(resolved).is_file():
        raise ScaffoldError(
            f"Multi-project workspace already initialized at {resolved} "
            "(`.forgecruise/workspace.yaml` exists). "
            "Use `forgecruise project add <id> --repo-url <url>` to register a repository "
            "instead of mixing single-repo and multi-project configurations."
        )

    resolved.mkdir(parents=True, exist_ok=True)
    cfg_file = config_file_path(resolved)
    if cfg_file.is_file():
        cfg = load_config(resolved)
    else:
        cfg = ProjectConfig(
            project_name=project_name or resolved.name or "forgecruise-project",
            default_branch=default_branch,
            protected_paths=list(MODERN_SCAFFOLD_PROTECTED_PATHS),
            boundary_policy=modern_scaffold_boundary_policy(),
        )
        save_config(resolved, cfg)

    specs_root = specs_root_path(resolved, cfg)
    spec_store = FilesystemSpecStore(specs_root, repo_root=resolved)
    spec_store.ensure_dirs()
    with RuntimeStore(runtime_db_path(resolved)) as store:
        store.sync_specs(spec_store.list_specs())

    result: dict[str, Any] = {
        "ok": True,
        "repo_root": str(resolved),
        "config_path": str(cfg_file),
        "specs_dir": str(specs_root),
        "project_name": cfg.project_name,
        "default_branch": cfg.default_branch,
    }
    if pr_template:
        created = write_pr_template(resolved)
        result["pr_template_path"] = str(resolved / ".github" / "pull_request_template.md")
        result["pr_template_created"] = created
    return result


def init_workspace(
    ws_root: Path,
    *,
    projects_dir: str = "projects",
    runner: RunnerKind = RunnerKind.MOCK,
    host: HostKind = HostKind.LOCAL,
    docs: bool = True,
    app_id: int | None = None,
    installation_id: int | None = None,
    bot_name: str | None = None,
    bot_email: str | None = None,
    private_key_path: str | None = None,
) -> tuple[dict[str, Any], WorkspaceConfig]:
    """Initialize a multi-project control-plane workspace (`.forgecruise/workspace.yaml`)."""
    resolved = ws_root.expanduser().resolve()
    if config_file_path(resolved).is_file():
        raise ScaffoldError(
            f"Single-repo ForgeCruise workspace already initialized at {resolved} "
            "(`.forgecruise/config.yaml` exists). "
            "Initialize multi-project workspaces in a separate control-plane directory."
        )

    if (app_id is None) != (installation_id is None):
        raise ScaffoldError(
            "Provide both `--app-id` and `--installation-id` together when configuring "
            "`github_app`."
        )

    ws_file = workspace_config_path(resolved)
    existing_cfg: WorkspaceConfig | None = None
    if ws_file.is_file():
        existing_cfg = load_workspace_config(resolved)

    merged_gh_app = merge_github_app_config(
        existing_cfg.github_app if existing_cfg is not None else None,
        app_id=app_id,
        installation_id=installation_id,
        bot_name=bot_name,
        bot_email=bot_email,
        private_key_path=private_key_path,
    )

    if existing_cfg is not None:
        ws_cfg = existing_cfg
        if merged_gh_app != existing_cfg.github_app:
            ws_cfg = existing_cfg.model_copy(update={"github_app": merged_gh_app})
            save_workspace_config(resolved, ws_cfg)
    else:
        try:
            ws_cfg = WorkspaceConfig(
                projects_dir=projects_dir,
                min_engine_version=__version__,
                runner=runner,
                host=host,
                github_app=merged_gh_app,
                protected_paths=list(MODERN_SCAFFOLD_PROTECTED_PATHS),
                boundary_policy=modern_scaffold_boundary_policy(),
            )
        except ValidationError as exc:
            raise ScaffoldError(f"Invalid workspace configuration: {exc}") from exc
        resolved.mkdir(parents=True, exist_ok=True)
        save_workspace_config(resolved, ws_cfg)

    ensure_gitignore_lines(resolved, [".forgecruise/state/", ".forgecruise/local.yaml", "*.pem"])
    created_docs = write_workspace_starter_docs(resolved, ws_cfg) if docs else []

    result = {
        "ok": True,
        "workspace_root": str(resolved),
        "workspace_config_path": str(ws_file),
        "projects_dir": str(resolved / ws_cfg.projects_dir),
        "min_engine_version": ws_cfg.min_engine_version,
        "runner": ws_cfg.runner.value,
        "host": ws_cfg.host.value,
        "created_docs": created_docs,
    }
    return result, ws_cfg
