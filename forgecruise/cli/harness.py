"""Harness telemetry, diagnostics, review eval, and Git-persisted Lesson commands."""

from __future__ import annotations

import json
import os
import re
import selectors
import shutil
import subprocess
import time
from contextlib import suppress
from pathlib import Path
from typing import (
    Annotated,
    Any,
    Literal,
)

import typer
from pydantic import ValidationError
from rich.markup import escape as rich_escape
from rich.table import Table

from forgecruise.cli._common import (
    JsonOpt,
    ProjectOpt,
    RepoPathOpt,
    _build_optional_skeptic_runner,
    _emit_json,
    _fail,
    _load_workspace,
    _resolve_owner_option,
    _resource_lock,
    console,
)
from forgecruise.config import (
    ENV_PROJECT,
    ENV_WORKSPACE,
    ConfigError,
    LessonPolicyConfig,
    ReviewPolicyConfig,
    RunnerKind,
    WorkspaceContext,
    _read_yaml_mapping,
    detect_git_origin_url,
    find_single_repo_root,
    find_workspace_root,
    list_workspace_projects,
    load_workspace_config,
    load_workspace_project_context,
    normalize_git_url,
    project_config_path,
    project_dir_path,
    read_default_workspace_hint,
    state_dir_path,
    workspace_config_path,
)
from forgecruise.engine._helpers import resolve_stage_runner_config
from forgecruise.engine._spec_drift import (
    _GitProbeRunner,
    _is_promisor_repo,
)
from forgecruise.factory import build_runner
from forgecruise.harness.lesson_health import (
    collect_lesson_git_audit,
    compute_lesson_health,
    resolve_lesson_audit_ref,
)
from forgecruise.harness.lessons import (
    FilesystemLessonStore,
    LessonInjector,
    LessonNotFoundError,
    LessonValidationError,
    render_lessons_prompt_section,
)
from forgecruise.harness.review_eval import (
    ReviewEvalBaselineDiff,
    ReviewEvalBlindingError,
    ReviewEvalError,
    ReviewEvalMatrixReport,
    compare_eval_reports,
    load_eval_report,
    load_eval_suite,
    resolve_case_outcome,
    run_review_eval_suite,
    save_eval_report,
)
from forgecruise.harness.telemetry import (
    compute_latency_sample_counts,
    compute_telemetry,
)
from forgecruise.models import (
    Lesson,
    LessonStatus,
    ReasoningEffort,
    RunDetail,
    SpecContract,
    SpecKind,
)
from forgecruise.ops.harness_brief import BriefInputError
from forgecruise.ops.lesson_curator import (
    LessonCuratorAdapter,
    ProjectGardenState,
    SubprocessLessonCurator,
    build_lesson_garden_brief,
    garden_lessons_and_materialize,
    load_garden_state,
    save_garden_state,
)
from forgecruise.ports import AgentRunner
from forgecruise.projections import (
    load_project_harness_data,
    open_readonly_runtime_store,
    query_project_harness_snapshot,
    redact_lesson,
    redact_lesson_health_summary,
    redact_payload,
    redact_text,
    resolve_lesson_evidence_scope,
)
from forgecruise.runners._protocol import DEFAULT_REVIEW_TIMEOUT_SEC, RunnerExecutionError
from forgecruise.specs import (
    SpecNotFoundError,
    SpecValidationError,
)
from forgecruise.store import RuntimeStore
from forgecruise.workspace import paths_may_overlap


def cmd_harness_report(
    owner: Annotated[
        str | None,
        typer.Option("--owner", help="Filter runs by Spec owner handle (or 'me')."),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Report execution KPIs and stage latency percentiles (read-only API parity)."""
    ctx, _spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    resolved_owner = _resolve_owner_option(ctx, owner, json_mode=json_mode) if owner else None
    store_res = open_readonly_runtime_store(ctx.runtime_db)
    try:
        data = load_project_harness_data(
            ctx,
            specs=_spec_store.list_specs(include_archived=True),
            store=store_res.store,
            owner=resolved_owner,
            include_steps=False,
            include_lessons=False,
        )
        t = compute_telemetry(data.runs, data.findings, events=data.events)
        sample_counts = compute_latency_sample_counts(data.runs)
    except (SpecValidationError, OSError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return
    finally:
        if store_res.store is not None:
            store_res.store.close()

    if json_mode:
        _emit_json(t.model_dump(mode="json"))
        return

    def _fmt_latency(name: str, p50_ms: int, p95_ms: int, count: int) -> str:
        if count <= 0:
            return f"{name} n/a (n=0)"
        return f"{name} {p50_ms}ms/{p95_ms}ms (n={count})"

    proj = rich_escape(ctx.config.project_name)
    console.print(
        f"[bold]Harness Telemetry ({proj})[/bold] — Total Runs: {t.total_runs} | "
        f"Merged: {t.merged_runs} | First-Pass Review: {t.first_pass_review_rate:.0%} "
        f"({t.reviewed_runs_count} reviewed) | Avg Auto-Fix Rounds: {t.avg_autofix_rounds}"
    )
    latency_parts = [
        _fmt_latency(
            "coding", t.coding_latency.p50_ms, t.coding_latency.p95_ms, sample_counts["coding"]
        ),
        _fmt_latency(
            "review", t.review_latency.p50_ms, t.review_latency.p95_ms, sample_counts["review"]
        ),
        _fmt_latency(
            "autofix",
            t.autofix_latency.p50_ms,
            t.autofix_latency.p95_ms,
            sample_counts["autofix"],
        ),
        _fmt_latency(
            "verify", t.verify_latency.p50_ms, t.verify_latency.p95_ms, sample_counts["verify"]
        ),
    ]
    console.print(f"  Stage Latencies (P50/P95): {' | '.join(latency_parts)}")


def cmd_harness_diagnose(
    owner: Annotated[
        str | None,
        typer.Option("--owner", help="Filter runs by Spec owner handle (or 'me')."),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Cluster recurring failures and emit read-only improvement suggestions (API parity)."""
    ctx, _spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    resolved_owner = _resolve_owner_option(ctx, owner, json_mode=json_mode) if owner else None
    store_res = open_readonly_runtime_store(ctx.runtime_db)
    try:
        snapshot = query_project_harness_snapshot(
            ctx,
            specs=_spec_store.list_specs(include_archived=True),
            store=store_res.store,
            owner=resolved_owner,
            redact=True,
            runtime_status=store_res.status,
        )
    except (SpecValidationError, OSError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return
    finally:
        if store_res.store is not None:
            store_res.store.close()

    if json_mode:
        _emit_json(snapshot.model_dump(mode="json"))
        return

    if not snapshot.clusters and not snapshot.suggestions:
        console.print("[green]No recurring failure clusters or improvement advisories.[/green]")
        return

    if snapshot.clusters:
        console.print("[bold]Failure Clusters[/bold]")
        for cluster in snapshot.clusters:
            occ = cluster.occurrence_count or cluster.count
            merged_note = (
                f", {cluster.merged_deliveries} merged" if cluster.merged_deliveries > 0 else ""
            )
            dur_note = (
                f" | {cluster.measured_ms}ms ({cluster.measured_count} measured)"
                if cluster.measured_count > 0
                else ""
            )
            latest_ev = cluster.latest_evidence[0] if cluster.latest_evidence else None
            ev_note = (
                f"\n  Latest: {rich_escape(latest_ev.run_id)} ({rich_escape(latest_ev.spec_id)}) — "
                f"{rich_escape(latest_ev.summary)}"
                if latest_ev is not None
                else ""
            )
            console.print(
                f"  [bold]{rich_escape(cluster.cluster_key)}[/bold] — "
                f"{occ} occurrence(s), {cluster.affected_attempts} attempt(s), "
                f"{cluster.affected_deliveries} delivery(ies){merged_note}{dur_note}{ev_note}"
            )

    for sug in snapshot.suggestions:
        console.print(
            f"[bold]{rich_escape(sug.id)}[/bold] [{sug.severity.value.upper()}] "
            f"{rich_escape(sug.title)}\n"
            f"  Evidence: {rich_escape(sug.evidence)}\n"
            f"  Command:  `{rich_escape(sug.cli_command)}`"
        )


def _format_eval_ratio(value: float | None, num: int, den: int) -> str:
    if value is None:
        return "n/a"
    return f"{value:.1%} ({num}/{den})"


def _format_eval_outcome_label(outcome: str) -> str:
    labels = {
        "complete_zero_finding_pass": "[green]COMPLETE (0-pass)[/green]",
        "complete_with_findings": "[cyan]COMPLETE (findings)[/cyan]",
        "incomplete": "[yellow]INCOMPLETE[/yellow]",
        "failed": "[bold red]FAILED[/bold red]",
        "skipped": "[dim]SKIPPED[/dim]",
    }
    return labels.get(outcome, rich_escape(outcome))


def _render_harness_eval_report(
    report: ReviewEvalMatrixReport,
    baseline_diff: ReviewEvalBaselineDiff | None,
    *,
    output_path: Path | None = None,
) -> None:
    o = report.overall
    console.print(
        f"[bold]Offline Review Evaluation ({rich_escape(report.suite_name)})[/bold] — "
        f"Cases: {o.total_cases} | "
        f"Complete (0-finding pass): [green]{o.complete_zero_finding_passes}[/green] | "
        f"Complete (findings): [cyan]{o.complete_with_findings_cases}[/cyan] | "
        f"Incomplete: [yellow]{o.incomplete_cases}[/yellow] | "
        f"Failed: [red]{o.failed_cases}[/red] | "
        f"Skipped: [dim]{o.skipped_cases}[/dim]"
    )
    recall_str = _format_eval_ratio(
        o.blocker_recall,
        o.blocker_recall_numerator,
        o.blocker_recall_denominator,
    )
    precision_str = _format_eval_ratio(
        o.precision,
        o.precision_numerator,
        o.precision_denominator,
    )
    console.print(
        f"  Blocker Recall: {recall_str} | "
        f"Precision: {precision_str} | "
        f"Clean Control: {o.clean_control_complete_passes}/{o.clean_control_cases} "
        f"complete pass(es), {o.clean_control_false_positives} FP(s) | "
        f"Calls: {o.total_calls} | Provider: {o.provider_duration_ms}ms | "
        f"Wall: {o.wall_duration_ms}ms"
    )

    table = Table(title="Evaluation Cases")
    table.add_column("Case", style="bold")
    table.add_column("Risk")
    table.add_column("Bucket")
    table.add_column("Outcome", no_wrap=True)
    table.add_column("Matched")
    table.add_column("FPs")
    table.add_column("Calls")
    table.add_column("Detail")
    for item in report.case_results:
        outcome = resolve_case_outcome(item)
        matched_str = (
            f"{len(item.matched_defect_ids)}/{len(item.expected_defect_ids)}"
            if item.expected_defect_ids
            else "-"
        )
        details: list[str] = []
        if item.incomplete_reason:
            details.append(item.incomplete_reason)
        if item.missed_defect_ids:
            details.append(f"missed={','.join(item.missed_defect_ids)}")
        if item.forbidden_false_positive_hits:
            details.append(f"forbidden_fp={','.join(item.forbidden_false_positive_hits)}")
        detail_text = "; ".join(details)
        if len(detail_text) > 100:
            detail_text = detail_text[:97] + "..."
        table.add_row(
            rich_escape(item.case_id),
            rich_escape(item.risk_class),
            rich_escape(item.diff_size_bucket),
            _format_eval_outcome_label(outcome),
            matched_str,
            str(item.false_positive_count),
            str(item.total_calls),
            rich_escape(detail_text),
        )
    console.print(table)

    if output_path is not None:
        console.print(f"Saved report: {rich_escape(str(output_path))}")

    if baseline_diff is not None:
        style = "bold red" if baseline_diff.has_regressions else "green"
        console.print(f"[{style}]Baseline Diff:[/{style}] {rich_escape(baseline_diff.summary)}")
        for reg in baseline_diff.regressions:
            slice_tag = rich_escape(f"[{reg.slice_dimension}:{reg.slice_value}]")
            console.print(
                f"  [red]REGRESSED[/red] {slice_tag} {rich_escape(reg.detail or reg.metric)}"
            )
        for imp in baseline_diff.improvements:
            slice_tag = rich_escape(f"[{imp.slice_dimension}:{imp.slice_value}]")
            console.print(
                f"  [green]IMPROVED[/green]  {slice_tag} {rich_escape(imp.detail or imp.metric)}"
            )


def _discover_eval_workspace() -> WorkspaceContext | None:
    """Use an implicit workspace hint only for a uniquely matching Git origin."""
    hint = read_default_workspace_hint()
    if hint is None or not workspace_config_path(hint).is_file():
        return None
    if not (origin := detect_git_origin_url(Path("."))):
        return None
    key = normalize_git_url(origin)
    cfg = load_workspace_config(hint)
    matches = []
    for project in list_workspace_projects(hint):
        config_path = project_config_path(project_dir_path(hint, cfg, project))
        url = _read_yaml_mapping(config_path).get("repo_url")
        if key and isinstance(url, str) and normalize_git_url(url) == key:
            matches.append(project)
    if len(matches) > 1:
        raise ConfigError(
            f"Multiple projects match the Git origin in {hint}. "
            f"Pass --project to select one of: {', '.join(matches)}."
        )
    return load_workspace_project_context(hint, matches[0]) if matches else None


def cmd_harness_eval(
    suite: Annotated[
        Path,
        typer.Option(
            "--suite",
            help="Path to a JSON/YAML offline review evaluation suite file or fixture directory.",
        ),
    ],
    runner: Annotated[
        RunnerKind | None,
        typer.Option(
            "--runner",
            help="Headless independent reviewer backend (mock, codex, antigravity; never orca).",
        ),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", help="Optional unified model override for evaluated reviews."),
    ] = None,
    effort: Annotated[
        ReasoningEffort | None,
        typer.Option("--effort", help="Optional unified reasoning effort override."),
    ] = None,
    policy_profile: Annotated[
        str,
        typer.Option("--policy-profile", help="Policy profile label recorded in matrix slices."),
    ] = "default",
    suite_name: Annotated[
        str | None,
        typer.Option("--suite-name", help="Optional suite name recorded in the eval report."),
    ] = None,
    case_ids: Annotated[
        list[str] | None,
        typer.Option(
            "--case",
            help="Optional case_id filter (repeatable); executes only matching cases.",
        ),
    ] = None,
    baseline: Annotated[
        Path | None,
        typer.Option(
            "--baseline",
            help="Path to a saved evaluation report JSON for deterministic A/B regression diff.",
        ),
    ] = None,
    out: Annotated[
        Path | None,
        typer.Option(
            "--out",
            help="Optional path to persist the canonical evaluation matrix report JSON.",
        ),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Run blinded 0-Lessons offline review evaluation suites and optional `--baseline` diffs."""
    if runner == RunnerKind.ORCA:
        _fail(
            "`orca` cannot be used as an Independent Reviewer (`--runner`); "
            "select a headless reviewer backend (antigravity, codex, mock).",
            json_mode=json_mode,
            exit_code=2,
        )
        return

    clean_profile = policy_profile.strip()
    if not clean_profile:
        _fail("--policy-profile cannot be empty.", json_mode=json_mode, exit_code=2)
        return

    ctx: WorkspaceContext | None = None
    if (
        path is not None
        or project is not None
        or find_single_repo_root(Path(".")) is not None
        or find_workspace_root(Path(".")) is not None
        or os.environ.get(ENV_WORKSPACE, "").strip()
        or os.environ.get(ENV_PROJECT, "").strip()
    ):
        ctx, _spec_store, _lesson_store = _load_workspace(
            path, project=project, json_mode=json_mode
        )
    else:
        try:
            ctx = _discover_eval_workspace()
        except ConfigError as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=2)
            return

    explicit_model = model.strip() if model and model.strip() else None
    if ctx is not None:
        cfg = ctx.config
        eff_kind, cfg_model, cfg_effort, _ = resolve_stage_runner_config(
            cfg,
            "review",
            execution_stage="dispatch",
            runner_override=runner,
        )
        eff_model = explicit_model or cfg_model
        eff_effort = effort or cfg_effort
        review_policy = cfg.review_policy
        review_timeout_sec: int | None = cfg.review_timeout_sec
        agent_idle_timeout_sec: int | None = cfg.agent_idle_timeout_sec
    else:
        eff_kind = runner or RunnerKind.MOCK
        eff_model = explicit_model
        eff_effort = effort
        review_policy = ReviewPolicyConfig()
        review_timeout_sec = None
        agent_idle_timeout_sec = None

    if eff_kind == RunnerKind.ORCA:
        _fail(
            "`orca` cannot be used as an Independent Reviewer; pass `--runner` with a "
            "headless reviewer backend (antigravity, codex, mock).",
            json_mode=json_mode,
            exit_code=2,
        )
        return

    suite_path = suite.expanduser().resolve()
    try:
        loaded_cases = load_eval_suite(suite_path)
    except (ReviewEvalError, ReviewEvalBlindingError, ValidationError, ConfigError, OSError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    if case_ids:
        requested = [item.strip() for item in case_ids]
        if "" in requested:
            _fail("--case cannot be empty.", json_mode=json_mode, exit_code=1)
            return
        available_ids = {item.case_id for item in loaded_cases}
        unknown = [cid for cid in requested if cid not in available_ids]
        if unknown:
            _fail(
                f"Unknown --case id(s) not found in suite {suite_path}: {', '.join(unknown)}",
                json_mode=json_mode,
                exit_code=1,
            )
            return
        requested_set = set(requested)
        loaded_cases = [item for item in loaded_cases if item.case_id in requested_set]

    baseline_report: ReviewEvalMatrixReport | None = None
    if baseline is not None:
        try:
            baseline_report = load_eval_report(baseline.expanduser().resolve())
        except (ReviewEvalError, ValidationError, OSError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

    try:
        eval_runner: AgentRunner = build_runner(
            eff_kind,
            model=eff_model,
            effort=eff_effort,
            review_timeout_sec=review_timeout_sec,
            agent_idle_timeout_sec=agent_idle_timeout_sec,
        )
        skeptic_runner: AgentRunner | None = None
        if ctx is not None and review_policy.skeptic_verifier_mode != "off":
            effective_config = ctx.config.model_copy(
                update={
                    "review_runner": eff_kind,
                    "review_model": eff_model,
                    "review_effort": eff_effort,
                }
            )
            skeptic_runner = _build_optional_skeptic_runner(
                effective_config,
                eff_kind=eff_kind,
                eff_model=eff_model,
                eff_effort=eff_effort,
                check_explicit_override_only=True,
                runner_builder=build_runner,
            )
    except ConfigError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=2)
        return

    resolved_suite_name = (
        (suite_name.strip() if suite_name and suite_name.strip() else None)
        or (suite_path.stem if suite_path.is_file() else suite_path.name)
        or "review_eval"
    )

    try:
        report = run_review_eval_suite(
            loaded_cases,
            runner=eval_runner,
            policy=review_policy,
            policy_profile=clean_profile,
            model=eff_model,
            effort=eff_effort,
            skeptic_verifier_runner=skeptic_runner,
            review_timeout_sec=review_timeout_sec,
            suite_name=resolved_suite_name,
        )
    except (ReviewEvalError, ReviewEvalBlindingError, ConfigError, OSError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    saved_path: Path | None = None
    if out is not None:
        try:
            saved_path = save_eval_report(report, out.expanduser().resolve())
        except OSError as exc:
            _fail(f"Failed saving eval report to {out}: {exc}", json_mode=json_mode, exit_code=1)
            return

    baseline_diff: ReviewEvalBaselineDiff | None = (
        compare_eval_reports(report, baseline_report) if baseline_report is not None else None
    )
    ok = not baseline_diff.has_regressions if baseline_diff is not None else True

    if json_mode:
        _emit_json(
            {
                "ok": ok,
                "report": report.model_dump(mode="json"),
                "baseline_diff": (
                    baseline_diff.model_dump(mode="json") if baseline_diff is not None else None
                ),
                "output_path": str(saved_path) if saved_path is not None else None,
            }
        )
    else:
        _render_harness_eval_report(report, baseline_diff, output_path=saved_path)

    if not ok:
        raise typer.Exit(code=1)


_LESSON_STATUS_STYLES: dict[LessonStatus, str] = {
    LessonStatus.ACTIVE: "green",
    LessonStatus.CANDIDATE: "yellow",
    LessonStatus.DEPRECATED: "magenta",
    LessonStatus.ARCHIVED: "dim",
}


def _find_overlapping_lesson_globs(lessons: list[Lesson]) -> list[dict[str, Any]]:
    """Return active/candidate lesson pairs with shared SpecKind and overlapping `path_globs`."""
    scoped = sorted(
        (item for item in lessons if item.status in {LessonStatus.ACTIVE, LessonStatus.CANDIDATE}),
        key=lambda item: item.id,
    )
    overlaps: list[dict[str, Any]] = []
    for idx_a, les_a in enumerate(scoped):
        globs_a = [g.strip() for g in les_a.path_globs if g.strip()]
        if not globs_a:
            continue
        kinds_a = set(les_a.applies_to_kinds)
        for les_b in scoped[idx_a + 1 :]:
            globs_b = [g.strip() for g in les_b.path_globs if g.strip()]
            if not globs_b:
                continue
            shared_kinds = sorted(k.value for k in (kinds_a & set(les_b.applies_to_kinds)))
            if not shared_kinds:
                continue
            if paths_may_overlap(globs_a, globs_b):
                overlaps.append(
                    {
                        "lesson_a": les_a.id,
                        "lesson_b": les_b.id,
                        "shared_kinds": shared_kinds,
                        "globs_a": [redact_text(g) for g in globs_a],
                        "globs_b": [redact_text(g) for g in globs_b],
                    }
                )
    return overlaps


def _simulate_lesson_budget(
    lesson_store: FilesystemLessonStore,
    lessons: list[Lesson],
    policy: LessonPolicyConfig,
) -> dict[str, Any]:
    """Simulate active lesson injection budget per `SpecKind` against `policy`."""
    active_lessons = [item for item in lessons if item.status == LessonStatus.ACTIVE]
    injector = LessonInjector(lesson_store, policy=policy)
    by_kind: dict[str, dict[str, Any]] = {}
    for kind in SpecKind:
        eligible = [item for item in active_lessons if kind in item.applies_to_kinds]
        if not eligible:
            continue
        probe_spec = SpecContract(
            id="FIX-001",
            slug="budget-audit",
            title="Lesson budget audit",
            kind=kind,
            allowed_paths=[],
        )
        selected = injector.select_for_coding(probe_spec)
        selected_ids = [item.id for item in selected]
        selected_set = set(selected_ids)
        dropped_ids = [item.id for item in eligible if item.id not in selected_set]
        by_kind[kind.value] = {
            "eligible_count": len(eligible),
            "selected_ids": selected_ids,
            "dropped_ids": dropped_ids,
            "rendered_bytes": len(render_lessons_prompt_section(selected).encode("utf-8")),
            "total_eligible_bytes": len(render_lessons_prompt_section(eligible).encode("utf-8")),
            "within_budget": len(dropped_ids) == 0,
        }
    return {
        "max_injected_lessons": policy.max_injected_lessons,
        "max_injected_bytes": policy.max_injected_bytes,
        "active_lessons_count": len(active_lessons),
        "total_active_prompt_bytes": len(
            render_lessons_prompt_section(active_lessons).encode("utf-8")
        ),
        "by_kind": by_kind,
    }


def cmd_lesson_list(
    status: Annotated[LessonStatus | None, typer.Option("--status")] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """List Git-persisted engineering lessons under `specs/lessons/`."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    lessons, _errors = lesson_store.list_lessons_with_errors(status=status)
    lessons = [redact_lesson(item) for item in lessons]

    if json_mode:
        _emit_json([item.model_dump(mode="json") for item in lessons])
        return

    table = Table(title=f"ForgeCruise Engineering Lessons ({rich_escape(ctx.config.project_name)})")
    table.add_column("ID", style="bold")
    table.add_column("Status")
    table.add_column("Priority")
    table.add_column("Kinds")
    table.add_column("Globs")
    table.add_column("Title")
    for item in lessons:
        st_style = _LESSON_STATUS_STYLES.get(item.status, "")
        status_cell = (
            f"[{st_style}]{rich_escape(item.status.value)}[/{st_style}]"
            if st_style
            else rich_escape(item.status.value)
        )
        table.add_row(
            rich_escape(item.id),
            status_cell,
            rich_escape(item.priority.value),
            rich_escape(",".join(k.value for k in item.applies_to_kinds)),
            rich_escape(",".join(item.path_globs)),
            rich_escape(item.title),
        )
    console.print(table)


def cmd_lesson_stats(
    owner: Annotated[
        str | None,
        typer.Option("--owner", help="Filter runs by Spec owner handle (or 'me')."),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Display read-only per-lesson injection, recurrence, byte size, and health flags."""
    ctx, spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    resolved_owner = _resolve_owner_option(ctx, owner, json_mode=json_mode) if owner else None
    store_res = open_readonly_runtime_store(ctx.runtime_db)
    try:
        data = load_project_harness_data(
            ctx,
            specs=spec_store.list_specs(include_archived=True),
            store=store_res.store,
            owner=resolved_owner,
            include_steps=True,
            include_lessons=True,
            runtime_status=store_res.status,
        )
        evidence_scope = resolve_lesson_evidence_scope(
            runtime_status=data.runtime_status,
            owner=resolved_owner,
        )
        summaries = [
            redact_lesson_health_summary(item)
            for item in compute_lesson_health(
                lessons=data.lessons,
                runs=data.runs,
                steps=data.steps,
                findings=data.findings,
                specs_by_id=data.specs_by_id,
                policy=ctx.config.lesson_policy,
                project_id=ctx.project_id,
                evidence_scope=evidence_scope,
            )
        ]
    except (SpecValidationError, OSError) as exc:
        _fail(redact_text(str(exc)), json_mode=json_mode, exit_code=1)
        return
    finally:
        if store_res.store is not None:
            store_res.store.close()

    if json_mode:
        _emit_json([item.model_dump(mode="json") for item in summaries])
        return

    if evidence_scope != "project":
        console.print(
            f"[yellow]Evidence scope: {rich_escape(evidence_scope)} — "
            "global dormancy, graduation, and archive flags are suppressed.[/yellow]"
        )

    table = Table(title=f"Lesson Health Stats ({rich_escape(ctx.config.project_name)})")
    table.add_column("ID", style="bold")
    table.add_column("Status")
    table.add_column("Injected", justify="right")
    table.add_column("Clean", justify="right")
    table.add_column("Recurred", justify="right")
    table.add_column("Rate", justify="right")
    table.add_column("Bytes", justify="right")
    table.add_column("Flags")
    for item in summaries:
        table.add_row(
            rich_escape(item.lesson_id),
            rich_escape(item.status.value),
            str(item.inject_runs_count),
            "-"
            if item.reviewed_without_recurrence_count is None
            else str(item.reviewed_without_recurrence_count),
            "-" if item.recurrence_runs_count is None else str(item.recurrence_runs_count),
            "-" if item.recurrence_rate is None else f"{item.recurrence_rate:.0%}",
            f"{item.prompt_bytes} B",
            rich_escape(", ".join(flag.value for flag in item.flags)) or "-",
        )
    console.print(table)


def cmd_lesson_audit(
    owner: Annotated[
        str | None,
        typer.Option("--owner", help="Filter runs by Spec owner handle (or 'me')."),
    ] = None,
    ref: Annotated[
        str | None,
        typer.Option(
            "--ref",
            help=(
                "Optional Git branch or ref to audit against "
                "(defaults to target remote default branch, falling back to HEAD)."
            ),
        ),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Audit lesson health with Git glob/churn checks, overlapping globs, and budget simulation."""
    ctx, spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    resolved_owner = _resolve_owner_option(ctx, owner, json_mode=json_mode) if owner else None
    pinned_audit_ref: str | None = None
    if ref is not None and ref.strip():
        pinned_audit_ref = resolve_lesson_audit_ref(
            ctx.target_repo,
            watch_branch=ref,
            default_branch=None,
            allow_direct_ref=True,
        )
        if pinned_audit_ref is None:
            _fail(
                f"Cannot resolve Git ref {ref!r} in target repository {ctx.target_repo}.",
                json_mode=json_mode,
                exit_code=2,
            )
            return
    else:
        pinned_audit_ref = resolve_lesson_audit_ref(
            ctx.target_repo,
            default_branch=ctx.config.default_branch,
        )
    store_res = open_readonly_runtime_store(ctx.runtime_db)
    try:
        data = load_project_harness_data(
            ctx,
            specs=spec_store.list_specs(include_archived=True),
            store=store_res.store,
            owner=resolved_owner,
            include_steps=True,
            include_lessons=True,
            runtime_status=store_res.status,
        )
        evidence_scope = resolve_lesson_evidence_scope(
            runtime_status=data.runtime_status,
            owner=resolved_owner,
        )
        git_audit = collect_lesson_git_audit(
            ctx.target_repo,
            data.lessons,
            policy=ctx.config.lesson_policy,
            pinned_ref=pinned_audit_ref,
        )
        summaries = [
            redact_lesson_health_summary(item)
            for item in compute_lesson_health(
                lessons=data.lessons,
                runs=data.runs,
                steps=data.steps,
                findings=data.findings,
                specs_by_id=data.specs_by_id,
                policy=ctx.config.lesson_policy,
                project_id=ctx.project_id,
                evidence_scope=evidence_scope,
                git_audit_by_lesson=git_audit,
            )
        ]
        overlapping_globs = _find_overlapping_lesson_globs(data.lessons)
        budget_simulation = _simulate_lesson_budget(
            lesson_store,
            data.lessons,
            ctx.config.lesson_policy,
        )
    except (SpecValidationError, OSError) as exc:
        _fail(redact_text(str(exc)), json_mode=json_mode, exit_code=1)
        return
    finally:
        if store_res.store is not None:
            store_res.store.close()

    payload = {
        "project_name": ctx.config.project_name,
        "evidence_scope": evidence_scope,
        "runtime_status": data.runtime_status,
        "policy": ctx.config.lesson_policy.model_dump(mode="json"),
        "lessons": [item.model_dump(mode="json") for item in summaries],
        "overlapping_globs": overlapping_globs,
        "budget_simulation": budget_simulation,
    }
    if json_mode:
        _emit_json(payload)
        return

    if evidence_scope != "project":
        console.print(
            f"[yellow]Evidence scope: {rich_escape(evidence_scope)} — "
            "global dormancy, graduation, and archive flags are suppressed.[/yellow]"
        )

    table = Table(title=f"Lesson Audit ({rich_escape(ctx.config.project_name)})")
    table.add_column("ID", style="bold")
    table.add_column("Status")
    table.add_column("Injected", justify="right")
    table.add_column("Recurred", justify="right")
    table.add_column("Matched", justify="right")
    table.add_column("Churn", justify="right")
    table.add_column("Bytes", justify="right")
    table.add_column("Flags")
    for item in summaries:
        table.add_row(
            rich_escape(item.lesson_id),
            rich_escape(item.status.value),
            str(item.inject_runs_count),
            "-" if item.recurrence_runs_count is None else str(item.recurrence_runs_count),
            "-" if item.matched_files_count is None else str(item.matched_files_count),
            "-" if item.churn_commits is None else str(item.churn_commits),
            f"{item.prompt_bytes} B",
            rich_escape(", ".join(flag.value for flag in item.flags)) or "-",
        )
    console.print(table)

    if overlapping_globs:
        console.print(f"[bold]Overlapping Path Globs ({len(overlapping_globs)} pair(s))[/bold]")
        for pair in overlapping_globs:
            console.print(
                f"  {rich_escape(pair['lesson_a'])} <-> {rich_escape(pair['lesson_b'])} "
                f"(kinds={rich_escape(','.join(pair['shared_kinds']))})"
            )

    console.print(
        f"[bold]Prompt Budget Simulation[/bold]: "
        f"{budget_simulation['active_lessons_count']} active lesson(s), "
        f"{budget_simulation['total_active_prompt_bytes']} B total "
        f"(cap: {budget_simulation['max_injected_lessons']} lessons / "
        f"{budget_simulation['max_injected_bytes']} B)"
    )
    for kind_name, kind_sim in budget_simulation["by_kind"].items():
        status_note = (
            "[green]within budget[/green]"
            if kind_sim["within_budget"]
            else f"[yellow]dropped {len(kind_sim['dropped_ids'])}[/yellow]"
        )
        console.print(
            f"  {rich_escape(kind_name)}: selected {len(kind_sim['selected_ids'])}/"
            f"{kind_sim['eligible_count']} ({kind_sim['rendered_bytes']} B) — {status_note}"
        )


def _build_lesson_curator(
    *,
    runner_kind: Literal["codex", "antigravity"],
    model: str | None = None,
    effort: ReasoningEffort | None = None,
    timeout_sec: int = DEFAULT_REVIEW_TIMEOUT_SEC,
) -> LessonCuratorAdapter:
    """Construct a read-only headless `SubprocessLessonCurator` for `lesson garden`."""
    return SubprocessLessonCurator(
        runner_kind=runner_kind,
        model=model,
        effort=effort,
        timeout_sec=timeout_sec,
    )


def cmd_lesson_garden(
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help=(
                "Invoke the read-only curator preview with `auto_propose=False` and "
                "zero remote fetches, report writes, or state writes."
            ),
        ),
    ] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Bypass gardening cooldown checks only (never mutates active Lesson YAMLs).",
        ),
    ] = False,
    ref: Annotated[
        str | None,
        typer.Option(
            "--ref",
            help=(
                "Optional Git branch or ref to audit against "
                "(strictly resolved when provided; defaults to target default branch)."
            ),
        ),
    ] = None,
    runner: Annotated[
        RunnerKind | None,
        typer.Option(
            "--runner",
            help="Headless curator runner backend (codex or antigravity; never orca).",
        ),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Run a standalone report-only LessonCurator gardening pass (`auto_propose=False`)."""
    if runner is not None and runner not in {RunnerKind.CODEX, RunnerKind.ANTIGRAVITY}:
        _fail(
            f"`--runner` for `lesson garden` must be `codex` or `antigravity`, "
            f"got {runner.value!r}.",
            json_mode=json_mode,
            exit_code=2,
        )
        return

    ctx, _spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)

    pinned_audit_ref: str | None = None
    if ref is not None:
        clean_ref = ref.strip()
        if not clean_ref:
            _fail("--ref cannot be empty.", json_mode=json_mode, exit_code=2)
            return
        pinned_audit_ref = resolve_lesson_audit_ref(
            ctx.target_repo,
            watch_branch=clean_ref,
            default_branch=None,
            allow_direct_ref=True,
        )
        if pinned_audit_ref is None:
            _fail(
                f"Cannot resolve Git ref {ref!r} in target repository {ctx.target_repo}.",
                json_mode=json_mode,
                exit_code=2,
            )
            return
        effective_watch_branch = clean_ref
    else:
        pinned_audit_ref = resolve_lesson_audit_ref(
            ctx.target_repo,
            default_branch=ctx.config.default_branch,
        )
        effective_watch_branch = ctx.config.default_branch

    eff_kind, cfg_model, cfg_effort, _ = resolve_stage_runner_config(
        ctx.config,
        "review",
        execution_stage="dispatch",
        runner_override=runner,
    )
    curator_runner_kind: Literal["codex", "antigravity"]
    if runner is not None:
        curator_runner_kind = "antigravity" if runner == RunnerKind.ANTIGRAVITY else "codex"
        curator_model = cfg_model
        curator_effort = cfg_effort
    elif eff_kind in {RunnerKind.CODEX, RunnerKind.ANTIGRAVITY}:
        curator_runner_kind = "antigravity" if eff_kind == RunnerKind.ANTIGRAVITY else "codex"
        curator_model = cfg_model
        curator_effort = cfg_effort
    else:
        curator_runner_kind = "codex"
        curator_model = None
        curator_effort = None

    se_state_dir = state_dir_path(ctx.workspace_root) / "self_evolve"
    garden_state_path = se_state_dir / "garden_state.json"
    proj_key = ctx.project_id or ctx.config.project_name
    timeout_sec = ctx.config.review_timeout_sec or DEFAULT_REVIEW_TIMEOUT_SEC

    def _run_garden_pass() -> dict[str, Any]:
        garden_state = load_garden_state(garden_state_path)
        proj_garden = garden_state.projects.get(proj_key)
        garden_brief = build_lesson_garden_brief(
            ctx,
            watch_branch=effective_watch_branch,
            pinned_ref=pinned_audit_ref,
        )
        curator = _build_lesson_curator(
            runner_kind=curator_runner_kind,
            model=curator_model,
            effort=curator_effort,
            timeout_sec=timeout_sec,
        )
        garden_res = garden_lessons_and_materialize(
            ctx,
            garden_brief,
            curator,
            watch_branch=effective_watch_branch,
            last_gardened_at=proj_garden.last_gardened_at if proj_garden else None,
            last_gardened_merged_count=(
                proj_garden.last_gardened_merged_count if proj_garden else 0
            ),
            force_garden=force,
            auto_propose=False,
            dry_run=dry_run,
        )
        if garden_res.gardened and not dry_run:
            garden_state.projects[proj_key] = ProjectGardenState(
                last_gardened_at=garden_res.gardened_at,
                last_gardened_merged_count=garden_brief.merged_runs_count,
                last_report_path=garden_res.report_path,
            )
            save_garden_state(garden_state_path, garden_state, state_dir=se_state_dir)
        redacted_payload: dict[str, Any] = redact_payload(
            {
                "project_name": ctx.config.project_name,
                "project_id": proj_key,
                "pinned_ref": pinned_audit_ref,
                "runner": curator_runner_kind,
                "auto_propose": False,
                **garden_res.model_dump(mode="json"),
            }
        )
        return redacted_payload

    try:
        if dry_run:
            payload = _run_garden_pass()
        else:
            with _resource_lock(
                se_state_dir / "garden.lock",
                mode="lesson_garden",
                scope=f"lesson-garden:{ctx.workspace_root.name}",
                json_mode=json_mode,
            ):
                payload = _run_garden_pass()
    except (BriefInputError, RunnerExecutionError, ConfigError, ValueError, OSError) as exc:
        _fail(redact_text(str(exc)), json_mode=json_mode, exit_code=1)
        return

    if json_mode:
        _emit_json(payload)
        return

    if payload.get("skipped"):
        reason = redact_text(str(payload.get("skip_reason") or "cooldown"))
        console.print(f"[yellow]Skipped lesson gardening[/yellow]: {rich_escape(reason)}")
        return

    heading = (
        "[cyan]Lesson garden preview (dry-run, report-only)[/cyan]"
        if dry_run
        else "[green]Lesson garden completed (report-only)[/green]"
    )
    console.print(f"{heading} for [bold]{rich_escape(ctx.config.project_name)}[/bold]")
    decision = payload.get("decision")
    if isinstance(decision, dict):
        console.print(f"  Summary: {rich_escape(str(decision.get('summary') or ''))}")
        console.print(
            "  Proposals (advisory/report-only): "
            f"edits={len(decision.get('edit_proposals') or [])}, "
            f"merges={len(decision.get('merge_proposals') or [])}, "
            f"deprecations={len(decision.get('deprecate_recommendations') or [])}, "
            f"conflicts={len(decision.get('conflict_notes') or [])}, "
            f"graduations={len(decision.get('graduation_spec_proposals') or [])}"
        )
    for cmd in payload.get("deprecate_commands") or []:
        console.print(f"  Suggested deprecate: `{rich_escape(str(cmd))}`")
    report_path = payload.get("report_path")
    if report_path:
        console.print(f"  Report: {rich_escape(str(report_path))}")


_DISTILL_FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")

_DISTILL_GIT_STRIP_ENV_KEYS: frozenset[str] = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_SUPER_PREFIX",
        "GIT_PREFIX",
        "GIT_CONFIG",
        "GIT_EXTERNAL_DIFF",
    }
)


def _run_git_stdout_bounded(
    argv: list[str],
    *,
    env: dict[str, str],
    timeout_sec: float,
    max_bytes: int,
) -> bytes | None:
    """Run a local read-only Git command with strict timeout and stdout byte cap.

    Returns complete raw stdout bytes when exit code is 0 and output fits within `max_bytes`;
    discards incomplete/oversized/timed-out output gracefully by returning `None`.
    """
    try:
        proc = subprocess.Popen(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
    except OSError:
        return None

    assert proc.stdout is not None
    out_buf = bytearray()
    deadline = time.monotonic() + max(0.1, timeout_sec)
    exceeded = False
    timed_out = False

    try:
        os.set_blocking(proc.stdout.fileno(), False)
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                events = selector.select(min(0.05, remaining))
                if not events:
                    if proc.poll() is not None:
                        # Drain any buffered trailing bytes before exiting.
                        with suppress(BlockingIOError, OSError):
                            while True:
                                tail = os.read(proc.stdout.fileno(), 4096)
                                if not tail:
                                    break
                                out_buf.extend(tail)
                                if len(out_buf) > max_bytes:
                                    exceeded = True
                                    break
                        break
                    continue
                try:
                    chunk = os.read(proc.stdout.fileno(), min(4096, max_bytes + 1 - len(out_buf)))
                except BlockingIOError:
                    continue
                except OSError:
                    exceeded = True
                    break
                if not chunk:
                    break
                out_buf.extend(chunk)
                if len(out_buf) > max_bytes:
                    exceeded = True
                    break
    finally:
        with suppress(OSError):
            proc.stdout.close()
        if not timed_out and not exceeded:
            try:
                proc.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                timed_out = True
        if timed_out or exceeded or proc.poll() is None:
            with suppress(OSError):
                proc.kill()
            with suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=1.0)

    if timed_out or exceeded or proc.returncode != 0:
        return None
    return bytes(out_buf)


def _extract_local_commit_change_context(
    target_repo: Path,
    run_detail: RunDetail,
    *,
    timeout_sec: float = 5.0,
    max_bytes: int = 8192,
) -> tuple[str | None, bool]:
    """Extract a bounded, hook/ext-diff/textconv-disabled local commit `--stat` summary.

    Operates strictly on resolved full 40-char commit SHAs already present in `target_repo`
    (never reads the working tree, never fetches, never claims aggregate diffs as verified fixes).
    """
    raw_base = (run_detail.base_sha or "").strip()
    raw_head = (run_detail.head_sha or "").strip()
    if (
        not raw_base
        or not raw_head
        or not _DISTILL_FULL_SHA_RE.fullmatch(raw_base)
        or not _DISTILL_FULL_SHA_RE.fullmatch(raw_head)
        or raw_base.lower() == raw_head.lower()
        or not target_repo.is_dir()
    ):
        return None, False

    git_bin = shutil.which("git")
    if not git_bin:
        return None, False

    is_promisor, config_failed = _is_promisor_repo(
        _GitProbeRunner(target_repo, git_bin=git_bin, max_wall_sec=timeout_sec)
    )
    if is_promisor or config_failed:
        return None, False

    clean_env = {
        key: value
        for key, value in os.environ.items()
        if key not in _DISTILL_GIT_STRIP_ENV_KEYS and not key.startswith("GIT_CONFIG_")
    }
    clean_env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_ALLOW_PROTOCOL="",
    )

    base_cmd = [
        git_bin,
        "--no-optional-locks",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "diff.external=",
        "-c",
        "diff.mnemonicPrefix=false",
        "-C",
        str(target_repo),
    ]

    resolved_shas: list[str] = []
    for raw_sha in (raw_base, raw_head):
        raw_out = _run_git_stdout_bounded(
            [*base_cmd, "rev-parse", "--verify", "--quiet", f"{raw_sha}^{{commit}}"],
            env=clean_env,
            timeout_sec=timeout_sec,
            max_bytes=128,
        )
        if raw_out is None:
            return None, False
        resolved = raw_out.decode("utf-8", errors="replace").strip()
        if not _DISTILL_FULL_SHA_RE.fullmatch(resolved):
            return None, False
        resolved_shas.append(resolved)

    if resolved_shas[0].lower() == resolved_shas[1].lower():
        return None, False

    stat_bytes = _run_git_stdout_bounded(
        [
            *base_cmd,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--numstat",
            "-z",
            "--no-renames",
            resolved_shas[0],
            resolved_shas[1],
        ],
        env=clean_env,
        timeout_sec=timeout_sec,
        max_bytes=max_bytes,
    )
    if stat_bytes is None:
        return None, False

    # Width-limited --stat can discard token prefixes. Redact the complete NUL-delimited
    # payload first. With rename detection disabled each record has exactly one full path.
    redacted = redact_text(stat_bytes.decode("utf-8", errors="replace"))
    lines = []
    for record in redacted.rstrip("\0").split("\0")[:20]:
        fields = record.split("\t", 2)
        if len(fields) != 3:
            return None, False
        added, deleted, path = fields
        display_path = json.dumps(path, ensure_ascii=False)
        counts = "binary" if added == "-" else f"+{added} -{deleted}"
        lines.append(f"{display_path} | {counts}")
    # Aggregate base_sha..head_sha commits are never labeled as a proven adjacent fix pair.
    return "\n".join(lines), False


def cmd_lesson_distill(
    run_id: Annotated[str | None, typer.Option("--run", help="Target Run ID.")] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Distill a `candidate` lesson YAML from a multi-round Auto-Fix or paused Run."""
    ctx, spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    with (
        _resource_lock(
            ctx.state_dir / "lessons.lock",
            mode="lesson_distill",
            scope=f"lessons:{ctx.project_id or ctx.config.project_name}",
            json_mode=json_mode,
        ),
        RuntimeStore(ctx.runtime_db) as store,
    ):
        target_detail = None
        if run_id is not None:
            target_detail = store.get_run_detail(run_id)
            if target_detail is None:
                _fail(f"Run {run_id!r} not found", json_mode=json_mode, exit_code=1)
                return
        else:
            distilled = {lesson.source_run_id for lesson in lesson_store.list_lessons()}
            candidates = [
                r
                for r in store.list_runs()
                if r.id not in distilled and (r.autofix_round > 0 or r.needs_human_gate)
            ]
            if not candidates:
                _fail(
                    "No Auto-Fix or paused runs available to distill",
                    json_mode=json_mode,
                    exit_code=1,
                )
                return
            target_detail = store.get_run_detail(candidates[0].id)

        assert target_detail is not None
        try:
            spec = spec_store.get_spec(target_detail.spec_id)
        except (SpecNotFoundError, SpecValidationError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return
        change_ctx, change_verified = _extract_local_commit_change_context(
            ctx.target_repo,
            target_detail,
        )
        lesson = redact_lesson(
            lesson_store.distill_from_run(
                target_detail,
                spec,
                change_context=change_ctx,
                change_context_verified=change_verified,
            )
        )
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
            f"[green]Distilled candidate lesson[/green] [bold]{rich_escape(lesson.id)}[/bold]: "
            f"{rich_escape(lesson.title)}"
        )


def _set_lesson_status(
    *,
    lesson_id: str,
    status: LessonStatus,
    mode: str,
    verb: str,
    style: str,
    path: Path | None,
    project: str | None,
    json_mode: bool,
) -> None:
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    with _resource_lock(
        ctx.state_dir / "lessons.lock",
        mode=mode,
        scope=f"lessons:{ctx.project_id or ctx.config.project_name}",
        json_mode=json_mode,
    ):
        try:
            updated = lesson_store.set_status(lesson_id, status)
        except (LessonNotFoundError, LessonValidationError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return
        with RuntimeStore(ctx.runtime_db) as store:
            store.append_event("lesson.updated", f"{verb} lesson {updated.id}.")
    if json_mode:
        _emit_json(redact_lesson(updated).model_dump(mode="json"))
    else:
        console.print(f"[{style}]{verb} lesson {rich_escape(updated.id)}.[/{style}]")


def cmd_lesson_activate(
    lesson_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Promote a lesson to `active` so Coding and Auto-Fix runs inject it."""
    _set_lesson_status(
        lesson_id=lesson_id,
        status=LessonStatus.ACTIVE,
        mode="lesson_activate",
        verb="Activated",
        style="green",
        path=path,
        project=project,
        json_mode=json_mode,
    )


def cmd_lesson_archive(
    lesson_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Archive a retired lesson so it is no longer injected into Coding runs."""
    _set_lesson_status(
        lesson_id=lesson_id,
        status=LessonStatus.ARCHIVED,
        mode="lesson_archive",
        verb="Archived",
        style="yellow",
        path=path,
        project=project,
        json_mode=json_mode,
    )


def cmd_lesson_deprecate(
    lesson_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Deprecate an active lesson to begin shadow-retirement observation."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    with _resource_lock(
        ctx.state_dir / "lessons.lock",
        mode="lesson_deprecate",
        scope=f"lessons:{ctx.project_id or ctx.config.project_name}",
        json_mode=json_mode,
    ):
        try:
            updated = lesson_store.deprecate_lesson(lesson_id)
        except (LessonNotFoundError, LessonValidationError) as exc:
            _fail(redact_text(str(exc)), json_mode=json_mode, exit_code=1)
            return
        with RuntimeStore(ctx.runtime_db) as store:
            store.append_event("lesson.updated", f"Deprecated lesson {updated.id}.")
    if json_mode:
        _emit_json(redact_lesson(updated).model_dump(mode="json"))
    else:
        console.print(f"[yellow]Deprecated lesson {rich_escape(updated.id)}.[/yellow]")


def cmd_lesson_validate(
    lesson_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Record a fresh validation timestamp on an active or deprecated lesson."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    with _resource_lock(
        ctx.state_dir / "lessons.lock",
        mode="lesson_validate",
        scope=f"lessons:{ctx.project_id or ctx.config.project_name}",
        json_mode=json_mode,
    ):
        try:
            updated = lesson_store.validate_lesson(lesson_id)
        except (LessonNotFoundError, LessonValidationError) as exc:
            _fail(redact_text(str(exc)), json_mode=json_mode, exit_code=1)
            return
        with RuntimeStore(ctx.runtime_db) as store:
            store.append_event("lesson.updated", f"Validated lesson {updated.id}.")
    if json_mode:
        _emit_json(redact_lesson(updated).model_dump(mode="json"))
    else:
        console.print(f"[green]Validated lesson {rich_escape(updated.id)}.[/green]")


def cmd_lesson_promote(
    lesson_id: str,
    to: Annotated[
        str,
        typer.Option(
            "--to",
            help="Durable guardrail reference (e.g. lint rule, unit test, or CI workflow).",
        ),
    ],
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Archive an active or deprecated lesson after promoting it to a deterministic guardrail."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    with _resource_lock(
        ctx.state_dir / "lessons.lock",
        mode="lesson_promote",
        scope=f"lessons:{ctx.project_id or ctx.config.project_name}",
        json_mode=json_mode,
    ):
        try:
            updated = lesson_store.promote_lesson(lesson_id, to)
        except (LessonNotFoundError, LessonValidationError) as exc:
            _fail(redact_text(str(exc)), json_mode=json_mode, exit_code=1)
            return
        safe_target = redact_text(updated.promotion_target or to)
        with RuntimeStore(ctx.runtime_db) as store:
            store.append_event(
                "lesson.updated",
                f"Promoted lesson {updated.id} to {safe_target}.",
            )
    if json_mode:
        _emit_json(redact_lesson(updated).model_dump(mode="json"))
    else:
        console.print(
            f"[green]Promoted lesson {rich_escape(updated.id)}[/green] -> "
            f"{rich_escape(safe_target)}"
        )


def cmd_lesson_supersede(
    old_ids: Annotated[
        list[str],
        typer.Argument(help="One or more Lesson IDs to supersede and archive."),
    ],
    by: Annotated[
        str,
        typer.Option("--by", help="Successor Lesson ID replacing the old lesson(s)."),
    ],
    activate_new: Annotated[
        bool,
        typer.Option(
            "--activate-new/--no-activate-new",
            help="Activate the successor lesson if it is currently a candidate.",
        ),
    ] = True,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Atomically supersede one or more lessons with a replacement lesson."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    with _resource_lock(
        ctx.state_dir / "lessons.lock",
        mode="lesson_supersede",
        scope=f"lessons:{ctx.project_id or ctx.config.project_name}",
        json_mode=json_mode,
    ):
        try:
            updated_new, updated_olds = lesson_store.supersede_lessons(
                old_ids,
                by,
                activate_new=activate_new,
                tx_dir=ctx.state_dir,
            )
        except (LessonNotFoundError, LessonValidationError) as exc:
            _fail(redact_text(str(exc)), json_mode=json_mode, exit_code=1)
            return
        superseded_csv = ", ".join(item.id for item in updated_olds)
        with RuntimeStore(ctx.runtime_db) as store:
            store.append_event(
                "lesson.updated",
                f"Superseded {superseded_csv} by {updated_new.id}.",
            )
    redacted_new = redact_lesson(updated_new)
    redacted_olds = [redact_lesson(item) for item in updated_olds]
    if json_mode:
        _emit_json(
            {
                "new_lesson": redacted_new.model_dump(mode="json"),
                "superseded_lessons": [item.model_dump(mode="json") for item in redacted_olds],
            }
        )
    else:
        console.print(
            f"[green]Superseded {rich_escape(superseded_csv)}[/green] -> "
            f"[bold]{rich_escape(redacted_new.id)}[/bold] "
            f"({rich_escape(redacted_new.status.value)})"
        )


def register_harness_commands(
    *,
    harness_app: typer.Typer,
    lesson_app: typer.Typer,
) -> None:
    """Register `harness` and `lesson` subcommands in deterministic help order."""
    harness_app.command("report")(cmd_harness_report)
    harness_app.command("diagnose")(cmd_harness_diagnose)
    harness_app.command("eval")(cmd_harness_eval)

    lesson_app.command("list")(cmd_lesson_list)
    lesson_app.command("stats")(cmd_lesson_stats)
    lesson_app.command("audit")(cmd_lesson_audit)
    lesson_app.command("garden")(cmd_lesson_garden)
    lesson_app.command("distill")(cmd_lesson_distill)
    lesson_app.command("activate")(cmd_lesson_activate)
    lesson_app.command("archive")(cmd_lesson_archive)
    lesson_app.command("deprecate")(cmd_lesson_deprecate)
    lesson_app.command("validate")(cmd_lesson_validate)
    lesson_app.command("promote")(cmd_lesson_promote)
    lesson_app.command("supersede")(cmd_lesson_supersede)


__all__ = [
    "_extract_local_commit_change_context",
    "_run_git_stdout_bounded",
    "cmd_harness_diagnose",
    "cmd_harness_eval",
    "cmd_harness_report",
    "cmd_lesson_activate",
    "cmd_lesson_archive",
    "cmd_lesson_audit",
    "cmd_lesson_deprecate",
    "cmd_lesson_distill",
    "cmd_lesson_garden",
    "cmd_lesson_list",
    "cmd_lesson_promote",
    "cmd_lesson_stats",
    "cmd_lesson_supersede",
    "cmd_lesson_validate",
    "register_harness_commands",
]
