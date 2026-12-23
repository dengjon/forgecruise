"""Harness telemetry diagnostics and Git-persisted Lesson lifecycle CLI commands."""

from __future__ import annotations

from typing import Annotated

import typer
from rich.table import Table

from forgecruise.cli.runtime import (
    JsonOpt,
    ProjectOpt,
    RepoPathOpt,
    TargetRepoOpt,
    _emit_json,
    _fail,
    _load_workspace,
    console,
)
from forgecruise.harness.architecture import build_architecture_snapshot
from forgecruise.harness.diagnostics import build_harness_snapshot
from forgecruise.harness.lessons import (
    LessonNotFoundError,
    LessonValidationError,
)
from forgecruise.models import LessonStatus
from forgecruise.store import RuntimeStore


def cmd_harness_report(
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Report execution KPIs and stage latency percentiles."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    with RuntimeStore(ctx.runtime_db) as store:
        snapshot = build_harness_snapshot(
            runs=store.list_runs(),
            findings=store.list_all_findings(),
            lessons=lesson_store.list_lessons(),
            cli_project_flag=ctx.cli_project_flag,
            structural_diffs_by_run=store.list_run_structural_diffs(),
        )

    if json_mode:
        _emit_json(snapshot.telemetry.model_dump(mode="json"))
        return

    t = snapshot.telemetry
    proj = ctx.config.project_name
    console.print(
        f"[bold]Harness Telemetry ({proj})[/bold] — Total Runs: {t.total_runs} | "
        f"Merged: {t.merged_runs} | First-Pass Review: {t.first_pass_review_rate:.0%} | "
        f"Avg Auto-Fix Rounds: {t.avg_autofix_rounds}"
    )


def cmd_harness_diagnose(
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Cluster recurring failures and emit read-only improvement suggestions."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    with RuntimeStore(ctx.runtime_db) as store:
        snapshot = build_harness_snapshot(
            runs=store.list_runs(),
            findings=store.list_all_findings(),
            lessons=lesson_store.list_lessons(),
            cli_project_flag=ctx.cli_project_flag,
            structural_diffs_by_run=store.list_run_structural_diffs(),
        )

    if json_mode:
        _emit_json(snapshot.model_dump(mode="json"))
        return

    if not snapshot.suggestions:
        console.print(
            "[green]No recurring failure clusters or latency bottlenecks detected.[/green]"
        )
        return

    for sug in snapshot.suggestions:
        console.print(
            f"[bold]{sug.id}[/bold] [{sug.severity.value.upper()}] {sug.title}\n"
            f"  Evidence: {sug.evidence}\n"
            f"  Command:  `{sug.cli_command}`"
        )


def cmd_lesson_list(
    status: Annotated[LessonStatus | None, typer.Option("--status")] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """List Git-persisted engineering lessons under `specs/lessons/`."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    try:
        lessons = lesson_store.list_lessons(status=status)
    except LessonValidationError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    if json_mode:
        _emit_json([item.model_dump(mode="json") for item in lessons])
        return

    table = Table(title=f"ForgeCruise Engineering Lessons ({ctx.config.project_name})")
    table.add_column("ID", style="bold")
    table.add_column("Status")
    table.add_column("Kinds")
    table.add_column("Globs")
    table.add_column("Title")
    for item in lessons:
        table.add_row(
            item.id,
            item.status.value,
            ",".join(k.value for k in item.applies_to_kinds),
            ",".join(item.path_globs),
            item.title,
        )
    console.print(table)


def cmd_lesson_distill(
    run_id: Annotated[str | None, typer.Option("--run", help="Target Run ID.")] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Distill a `candidate` lesson YAML from a multi-round Auto-Fix or paused Run."""
    ctx, spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    with RuntimeStore(ctx.runtime_db) as store:
        target_detail = None
        if run_id is not None:
            target_detail = store.get_run_detail(run_id)
            if target_detail is None:
                _fail(f"Run {run_id!r} not found", json_mode=json_mode, exit_code=1)
                return
        else:
            candidates = [r for r in store.list_runs() if r.autofix_round > 0 or r.needs_human_gate]
            if not candidates:
                _fail(
                    "No Auto-Fix or paused runs available to distill",
                    json_mode=json_mode,
                    exit_code=1,
                )
                return
            target_detail = store.get_run_detail(candidates[0].id)

        assert target_detail is not None
        spec = spec_store.get_spec(target_detail.spec_id)
        lesson = lesson_store.distill_from_run(target_detail, spec)
        store.append_event(
            "lesson.updated",
            f"Distilled candidate lesson {lesson.id} from {target_detail.id}.",
            spec_id=spec.id,
            run_id=target_detail.id,
        )

    if json_mode:
        _emit_json(lesson.model_dump(mode="json"))
    else:
        console.print(
            f"[green]Distilled candidate lesson[/green] [bold]{lesson.id}[/bold]: {lesson.title}"
        )


def cmd_lesson_activate(
    lesson_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Promote a lesson to `active` so Coding and Auto-Fix runs inject it."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    try:
        updated = lesson_store.set_status(lesson_id, LessonStatus.ACTIVE)
    except (LessonNotFoundError, LessonValidationError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    with RuntimeStore(ctx.runtime_db) as store:
        store.append_event("lesson.updated", f"Activated lesson {updated.id}.")

    if json_mode:
        _emit_json(updated.model_dump(mode="json"))
    else:
        console.print(f"[green]Activated lesson {updated.id}.[/green]")


def cmd_lesson_archive(
    lesson_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Archive a retired lesson so it is no longer injected into Coding runs."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    try:
        updated = lesson_store.set_status(lesson_id, LessonStatus.ARCHIVED)
    except (LessonNotFoundError, LessonValidationError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    with RuntimeStore(ctx.runtime_db) as store:
        store.append_event("lesson.updated", f"Archived lesson {updated.id}.")

    if json_mode:
        _emit_json(updated.model_dump(mode="json"))
    else:
        console.print(f"[yellow]Archived lesson {updated.id}.[/yellow]")


def cmd_harness_arch(
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Inspect deterministic AST architecture layers, hotspots, and dependency violations."""
    ctx, _spec_store, _lesson_store = _load_workspace(
        path,
        project=project,
        repo_override=repo,
        json_mode=json_mode,
    )
    proj_id = ctx.project_id or ctx.config.project_name
    snapshot = build_architecture_snapshot(ctx.target_repo, project_id=proj_id)

    if json_mode:
        _emit_json(snapshot.model_dump(mode="json"))
        return

    sha_label = snapshot.head_sha[:8] if snapshot.head_sha else "working-tree"
    viol_style = "red" if snapshot.violation_count > 0 else "green"
    console.print(
        f"[bold]Architecture Map ({proj_id})[/bold] — "
        f"Modules: {snapshot.total_modules} | LOC: {snapshot.total_loc:,} | "
        f"HEAD: {sha_label} | "
        f"Violations: [{viol_style}]{snapshot.violation_count}[/{viol_style}]"
    )

    table = Table(show_header=True, header_style="bold")
    table.add_column("Layer")
    table.add_column("Modules", justify="right")
    table.add_column("LOC", justify="right")
    table.add_column("Hotspots", justify="right")
    for layer in snapshot.layers:
        table.add_row(
            layer.label,
            str(layer.module_count),
            f"{layer.total_loc:,}",
            str(layer.hotspot_count),
        )
    console.print(table)

    hotspots = [m for m in snapshot.modules if m.health == "hotspot"]
    if hotspots:
        console.print("[bold yellow]Hotspot Modules:[/bold yellow]")
        for mod in sorted(hotspots, key=lambda item: -item.loc)[:10]:
            console.print(
                f"  - {mod.file_path} ({mod.loc} LOC, fan-in={len(mod.imported_by)}, "
                f"fan-out={len(mod.imports)})"
            )

    violations = [edge for edge in snapshot.edges if edge.is_violation]
    if violations:
        console.print("[bold red]Dependency Violations:[/bold red]")
        for edge in violations[:15]:
            console.print(f"  - {edge.source} -> {edge.target}: {edge.violation_reason}")


def register_harness_commands(
    harness_app: typer.Typer,
    lesson_app: typer.Typer,
) -> None:
    """Register `harness *` and `lesson *` subcommands."""
    harness_app.command("report")(cmd_harness_report)
    harness_app.command("diagnose")(cmd_harness_diagnose)
    harness_app.command("arch")(cmd_harness_arch)
    lesson_app.command("list")(cmd_lesson_list)
    lesson_app.command("distill")(cmd_lesson_distill)
    lesson_app.command("activate")(cmd_lesson_activate)
    lesson_app.command("archive")(cmd_lesson_archive)
