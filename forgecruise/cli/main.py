"""Typer + Rich CLI assembly entrypoint for ForgeCruise."""

from __future__ import annotations

import typer
import uvicorn

from forgecruise.ade.orca import OrcaCLIClient
from forgecruise.cli.bot_cmds import register_bot_commands
from forgecruise.cli.doctor_cmd import register_doctor_command
from forgecruise.cli.harness_cmds import register_harness_commands
from forgecruise.cli.primitives_cmds import register_primitives_commands
from forgecruise.cli.run_cmds import register_run_commands
from forgecruise.cli.runtime import (
    JsonOpt,
    ProjectOpt,
    RepoPathOpt,
    TargetRepoOpt,
    VerifyStage,
    _build_engine,
    _build_github_token_provider,
    _build_host,
    _build_runner,
    _build_sandbox,
    _emit_json,
    _fail,
    _load_workspace,
    console,
    err_console,
)
from forgecruise.cli.spec_cmds import register_spec_commands
from forgecruise.cli.workspace_cmds import register_workspace_commands
from forgecruise.hosts.github import GitHubAppTokenProvider

app = typer.Typer(
    name="forgecruise",
    help="Self-hosted, GitHub-first autonomous software engineering engine.",
    no_args_is_help=True,
    add_completion=False,
)
workspace_app = typer.Typer(
    help="Initialize and manage multi-project control-plane workspaces.",
    no_args_is_help=True,
)
project_app = typer.Typer(
    help="Register, list, and sync target repositories inside a multi-project workspace.",
    no_args_is_help=True,
)
spec_app = typer.Typer(help="Author and govern unified Spec contracts.", no_args_is_help=True)
check_app = typer.Typer(
    help="Run deterministic control-plane guard checks against a worktree.",
    no_args_is_help=True,
)
run_app = typer.Typer(help="Drive autonomous orchestration runs.", no_args_is_help=True)
pr_app = typer.Typer(help="Approve Pull Requests clearing human gates.", no_args_is_help=True)
harness_app = typer.Typer(
    help="Inspect execution telemetry, failure clusters, and improvement advisories.",
    no_args_is_help=True,
)
lesson_app = typer.Typer(
    help="Manage Git-persisted, Reviewer-isolated engineering lessons.",
    no_args_is_help=True,
)
bot_app = typer.Typer(
    help="Configure and verify GitHub App Bot credentials on local or remote machines.",
    no_args_is_help=True,
)

app.add_typer(workspace_app, name="workspace")
app.add_typer(project_app, name="project")
app.add_typer(spec_app, name="spec")
app.add_typer(check_app, name="check")
app.add_typer(run_app, name="run")
app.add_typer(pr_app, name="pr")
app.add_typer(harness_app, name="harness")
app.add_typer(lesson_app, name="lesson")
app.add_typer(bot_app, name="bot")

register_workspace_commands(app, workspace_app, project_app)
register_doctor_command(app)
register_spec_commands(spec_app)
register_primitives_commands(app, check_app, pr_app)
register_run_commands(app, run_app)
register_harness_commands(harness_app, lesson_app)
register_bot_commands(bot_app)


def main() -> None:
    """Console script entrypoint."""
    app()


__all__ = [
    "GitHubAppTokenProvider",
    "JsonOpt",
    "OrcaCLIClient",
    "ProjectOpt",
    "RepoPathOpt",
    "TargetRepoOpt",
    "VerifyStage",
    "_build_engine",
    "_build_github_token_provider",
    "_build_host",
    "_build_runner",
    "_build_sandbox",
    "_emit_json",
    "_fail",
    "_load_workspace",
    "app",
    "bot_app",
    "check_app",
    "console",
    "err_console",
    "harness_app",
    "lesson_app",
    "main",
    "pr_app",
    "project_app",
    "run_app",
    "spec_app",
    "uvicorn",
    "workspace_app",
]

if __name__ == "__main__":
    main()
